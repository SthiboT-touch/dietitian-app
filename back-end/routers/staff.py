"""Staff directory and restricted administrator provisioning.

This is a backend foundation for the extra BRS roles. No staff role receives
client health record privileges or broad administrator permissions by default.
"""

import uuid
from datetime import datetime, timedelta
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

import config
import database
from role_management import (
    STAFF_ROLES,
    BRANCH_REQUIRED_ROLES,
    ROLE_LABELS,
    branch_id_for_manager,
    require_roles,
)
from security import hash_password
from state import (
    admins_db,
    appointments_db,
    branches_db,
    clients_db,
    staff_accounts_db,
    staff_sessions_db,
    users_db,
)

router = APIRouter(tags=["Staff Roles & Permissions"])
StaffRole = Literal[
    "reception", "branch_manager", "compliance_officer", "executive", "content_manager"
]


class StaffCreate(BaseModel):
    full_name: str = Field(min_length=2, max_length=200)
    email: str = Field(min_length=5, max_length=150)
    password: str = Field(min_length=12, max_length=128)
    role: StaffRole
    branch_id: Optional[str] = None


class StaffUpdate(BaseModel):
    role: StaffRole
    branch_id: Optional[str] = None
    is_active: bool


def _present(row):
    return {
        key: value for key, value in dict(row).items() if key not in ("password_hash", "password")
    }


def _check_branch(role, branch_id):
    if role in BRANCH_REQUIRED_ROLES and not branch_id:
        raise HTTPException(status_code=422, detail="This role requires a branch_id")
    if not branch_id:
        return
    if config.DATABASE_ENABLED:
        with database.cursor() as cursor:
            cursor.execute("SELECT 1 FROM branch WHERE branch_id = %s", (branch_id,))
            found = cursor.fetchone()
    else:
        found = branches_db.get(branch_id)
    if not found:
        raise HTTPException(status_code=422, detail="Branch does not exist")


def _ensure_unique_email(email):
    if config.DATABASE_ENABLED:
        with database.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM client WHERE LOWER(email) = LOWER(%s) "
                "UNION ALL SELECT 1 FROM dietitian WHERE LOWER(email) = LOWER(%s) "
                "UNION ALL SELECT 1 FROM admin WHERE LOWER(email) = LOWER(%s) "
                "UNION ALL SELECT 1 FROM staff_account WHERE LOWER(email) = LOWER(%s) LIMIT 1",
                (email, email, email, email),
            )
            taken = cursor.fetchone() is not None
    else:
        taken = any(
            u.get("email", "").casefold() == email.casefold()
            for u in list(users_db.values())
            + list(admins_db.values())
            + list(staff_accounts_db.values())
        )
    if taken:
        raise HTTPException(status_code=409, detail="An account with this email already exists")


@router.get("/api/v1/auth/roles")
def list_available_roles(identity=Depends(require_roles("admin"))):
    """Administrative view of available roles, not access to clinical records."""
    return [{"role": k, "label": v} for k, v in ROLE_LABELS.items()]


@router.get("/api/v1/staff/me")
def my_staff_profile(identity=Depends(require_roles(*sorted(STAFF_ROLES)))):
    _, staff_id = identity
    if config.DATABASE_ENABLED:
        with database.cursor() as cursor:
            cursor.execute(
                "SELECT staff_id, full_name, email, role, branch_id, is_active "
                "FROM staff_account WHERE staff_id = %s",
                (staff_id,),
            )
            record = cursor.fetchone()
    else:
        record = staff_accounts_db.get(staff_id)
    if not record or not record.get("is_active", False):
        raise HTTPException(status_code=401, detail="Staff account is not active")
    return _present(record)


@router.get("/api/v1/branch-manager/overview")
def branch_manager_overview(identity=Depends(require_roles("branch_manager"))):
    """Branch-scoped, nonclinical summary for the assigned manager only."""
    _, staff_id = identity
    if config.DATABASE_ENABLED:
        with database.cursor() as cursor:
            cursor.execute(
                "SELECT s.branch_id, b.name AS branch_name "
                "FROM staff_account s JOIN branch b ON b.branch_id = s.branch_id "
                "WHERE s.staff_id = %s AND s.is_active = TRUE AND s.role = 'branch_manager'",
                (staff_id,),
            )
            branch = cursor.fetchone()
            if not branch:
                raise HTTPException(status_code=403, detail="No active branch assignment")
            cursor.execute(
                "SELECT role, COUNT(*) AS total FROM staff_account "
                "WHERE branch_id = %s AND is_active = TRUE GROUP BY role",
                (branch["branch_id"],),
            )
            role_counts = {row["role"]: row["total"] for row in cursor.fetchall()}
            cursor.execute(
                "SELECT COUNT(*) AS total FROM dietitian WHERE branch_id = %s",
                (branch["branch_id"],),
            )
            dietitian_count = cursor.fetchone()["total"]
    else:
        manager = staff_accounts_db.get(staff_id)
        if not manager or not manager.get("is_active") or manager.get("role") != "branch_manager":
            raise HTTPException(status_code=403, detail="No active branch assignment")
        branch = branches_db.get(manager.get("branch_id"))
        if not branch:
            raise HTTPException(status_code=403, detail="No active branch assignment")
        role_counts = {}
        for member in staff_accounts_db.values():
            if member.get("is_active") and member.get("branch_id") == manager["branch_id"]:
                role = member["role"]
                role_counts[role] = role_counts.get(role, 0) + 1
        dietitian_count = sum(
            user.get("type") == "dietitian"
            and str(user.get("branch_id")) == str(manager["branch_id"])
            for user in users_db.values()
        )
        branch = {"branch_id": manager["branch_id"], "branch_name": branch.get("name", "Branch")}
    return {
        "branch_id": branch["branch_id"],
        "branch_name": branch["branch_name"],
        "active_staff": sum(role_counts.values()),
        "reception_staff": role_counts.get("reception", 0),
        "branch_managers": role_counts.get("branch_manager", 0),
        "dietitians": dietitian_count,
    }


URGENT_REQUEST_WINDOW = timedelta(hours=48)
MAX_BRANCH_APPOINTMENTS = 500


def _as_datetime(value):
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


@router.get("/api/v1/branch-manager/appointments")
def branch_manager_appointments(identity=Depends(require_roles("branch_manager"))):
    """Today's and upcoming appointments for the manager's branch.

    Scheduling details only (who, when, status); no clinical notes.
    """
    branch_id = branch_id_for_manager(identity[1])
    if config.DATABASE_ENABLED:
        with database.cursor() as cursor:
            cursor.execute("SELECT name FROM branch WHERE branch_id = %s", (branch_id,))
            branch = cursor.fetchone()
            cursor.execute(
                "SELECT dietitian_id, TRIM(first_name || ' ' || last_name) AS full_name, status "
                "FROM dietitian WHERE branch_id = %s ORDER BY LOWER(first_name), LOWER(last_name)",
                (branch_id,),
            )
            dietitians = [dict(row) for row in cursor.fetchall()]
            cursor.execute(
                "SELECT a.appointment_id, a.date_time, a.duration, a.status, a.appointment_type, "
                "a.consultation_type, a.visit_type, a.dietitian_id, a.client_id, c.name AS patient_name "
                "FROM appointment a JOIN dietitian d ON d.dietitian_id = a.dietitian_id "
                "LEFT JOIN client c ON c.client_id = a.client_id "
                "WHERE d.branch_id = %s ORDER BY a.date_time DESC LIMIT 2000",
                (branch_id,),
            )
            rows = [dict(row) for row in cursor.fetchall()]
        branch_name = branch["name"] if branch else "Branch"
    else:
        branch_name = branches_db.get(branch_id, {}).get("name", "Branch")
        dietitians = [
            {"dietitian_id": str(user_id), "full_name": user.get("full_name") or user.get("name", ""), "status": user.get("status")}
            for user_id, user in users_db.items()
            if user.get("type") == "dietitian" and str(user.get("branch_id")) == str(branch_id)
        ]
        branch_dietitians = {item["dietitian_id"] for item in dietitians}
        rows = [
            {
                **appointment,
                "date_time": appointment.get("appointment_date"),
                "patient_name": (clients_db.get(appointment.get("client_id")) or users_db.get(appointment.get("client_id")) or {}).get("full_name")
                or (clients_db.get(appointment.get("client_id")) or users_db.get(appointment.get("client_id")) or {}).get("name"),
            }
            for appointment in appointments_db.values()
            if str(appointment.get("dietitian_id")) in branch_dietitians
        ]

    names = {str(item["dietitian_id"]): item["full_name"] for item in dietitians}
    appointments = []
    for row in rows:
        when = _as_datetime(row.get("date_time"))
        if when is None:
            continue
        now = datetime.now(when.tzinfo) if when.tzinfo else datetime.now()
        start_of_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if when < start_of_today:
            continue
        status = str(row.get("status") or "PENDING").upper()
        appointments.append({
            "appointment_id": str(row["appointment_id"]),
            "appointment_date": when.isoformat(),
            "duration": row.get("duration"),
            "status": status,
            "appointment_type": row.get("appointment_type"),
            "consultation_type": row.get("consultation_type"),
            "visit_type": row.get("visit_type"),
            "dietitian_id": str(row.get("dietitian_id")),
            "dietitian_name": names.get(str(row.get("dietitian_id")), "Dietitian"),
            "patient_name": row.get("patient_name") or "Patient",
            # A request for a visit in the next 48 hours needs a decision soon.
            "needs_decision": status == "PENDING" and now <= when <= now + URGENT_REQUEST_WINDOW,
        })
    appointments.sort(key=lambda item: item["appointment_date"])
    return {
        "branch_id": branch_id,
        "branch_name": branch_name,
        "dietitians": [{"dietitian_id": str(item["dietitian_id"]), "full_name": item["full_name"]} for item in dietitians],
        "appointments": appointments[:MAX_BRANCH_APPOINTMENTS],
    }


@router.get("/api/v1/admin/staff")
def list_staff(identity=Depends(require_roles("admin", "branch_manager"))):
    branch_id = branch_id_for_manager(identity[1]) if identity[0] == "branch_manager" else None
    if config.DATABASE_ENABLED:
        with database.cursor() as cursor:
            query = (
                "SELECT staff_id, full_name, email, role, branch_id, is_active "
                "FROM staff_account "
            )
            if branch_id:
                query += "WHERE branch_id = %s AND role IN ('reception', 'branch_manager') "
            query += "ORDER BY LOWER(full_name)"
            cursor.execute(query, (branch_id,) if branch_id else None)
            rows = [dict(row) for row in cursor.fetchall()]
    else:
        rows = [
            _present(record)
            for record in staff_accounts_db.values()
            if not branch_id
            or (
                str(record.get("branch_id")) == branch_id
                and record.get("role") in {"reception", "branch_manager"}
            )
        ]
        rows.sort(key=lambda row: row["full_name"].casefold())
    if branch_id:
        return [
            {**row, "can_manage": row["role"] == "reception"}
            for row in rows
        ]
    return rows


@router.post("/api/v1/admin/staff", status_code=201)
def create_staff(data: StaffCreate, identity=Depends(require_roles("admin", "branch_manager"))):
    email = data.email.strip().lower()
    name = data.full_name.strip()
    if not name or not email or "@" not in email:
        raise HTTPException(status_code=422, detail="Valid full name and email are required")
    if identity[0] == "branch_manager":
        if data.role != "reception":
            raise HTTPException(status_code=403, detail="Branch managers can create reception accounts only")
        branch_id = branch_id_for_manager(identity[1])
        if data.branch_id and str(data.branch_id) != branch_id:
            raise HTTPException(status_code=403, detail="Staff must be assigned to your branch")
    else:
        branch_id = data.branch_id
    _check_branch(data.role, branch_id)
    _ensure_unique_email(email)
    record = {
        "staff_id": str(uuid.uuid4()),
        "full_name": name,
        "email": email,
        "password_hash": hash_password(data.password),
        "role": data.role,
        "branch_id": branch_id,
        "is_active": True,
    }
    if config.DATABASE_ENABLED:
        with database.cursor() as cursor:
            cursor.execute(
                "INSERT INTO staff_account "
                "(staff_id, full_name, email, password_hash, role, branch_id, is_active) "
                "VALUES (%s, %s, %s, %s, %s, %s, TRUE)",
                (
                    record["staff_id"],
                    name,
                    email,
                    record["password_hash"],
                    data.role,
                    branch_id,
                ),
            )
    else:
        staff_accounts_db[record["staff_id"]] = record
    return _present(record)


@router.put("/api/v1/admin/staff/{staff_id}")
def update_staff(
    staff_id: str,
    data: StaffUpdate,
    identity=Depends(require_roles("admin", "branch_manager")),
):
    if identity[0] == "branch_manager":
        if staff_id == identity[1]:
            raise HTTPException(status_code=403, detail="Branch managers cannot change their own account")
        if data.role != "reception":
            raise HTTPException(status_code=403, detail="Branch managers can manage reception accounts only")
        branch_id = branch_id_for_manager(identity[1])
        if data.branch_id and str(data.branch_id) != branch_id:
            raise HTTPException(status_code=403, detail="Staff must remain assigned to your branch")
    else:
        branch_id = data.branch_id
    _check_branch(data.role, branch_id)
    if config.DATABASE_ENABLED:
        with database.cursor() as cursor:
            if identity[0] == "branch_manager":
                cursor.execute(
                    "SELECT role, branch_id FROM staff_account WHERE staff_id = %s FOR UPDATE",
                    (staff_id,),
                )
                current = cursor.fetchone()
                if (
                    not current
                    or current["role"] != "reception"
                    or str(current["branch_id"]) != branch_id
                ):
                    raise HTTPException(status_code=404, detail="Staff account not found")
            cursor.execute(
                "UPDATE staff_account SET role = %s, branch_id = %s, is_active = %s, "
                "updated_at = NOW() WHERE staff_id = %s "
                "RETURNING staff_id, full_name, email, role, branch_id, is_active",
                (data.role, branch_id, data.is_active, staff_id),
            )
            record = cursor.fetchone()
    else:
        record = staff_accounts_db.get(staff_id)
        if identity[0] == "branch_manager" and (
            not record
            or record.get("role") != "reception"
            or str(record.get("branch_id")) != branch_id
        ):
            raise HTTPException(status_code=404, detail="Staff account not found")
        if record:
            record.update(role=data.role, branch_id=branch_id, is_active=data.is_active)
    if not record:
        raise HTTPException(status_code=404, detail="Staff account not found")
    # Changes take effect immediately: old sessions cannot retain an outdated role.
    for token, account in list(staff_sessions_db.items()):
        if account == staff_id:
            staff_sessions_db.pop(token, None)
    return _present(record)
