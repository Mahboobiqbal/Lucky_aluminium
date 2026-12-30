import json
import logging
import secrets
from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import Date, DateTime, delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from database import get_db
from models.backup import Backup
from models.customer import Customer
from models.product import Product
from models.quotation import Quotation, QuotationItem
from models.order import Order, OrderItem
from models.invoice import Invoice, InvoiceItem
from models.payment import Payment
from models.expense import Expense
from models.supplier import Supplier
from models.purchase import Purchase, PurchaseItem
from models.inventory import InventoryItem
from models.measurement import Measurement
from models.setting import Setting
from models.user import User, UserPermission
from schemas.backup import BackupResponse
from utils.auth import hash_password
from utils.dates import naive
from utils.deps import require_permission, require_role

router = APIRouter(prefix="/api/backup", tags=["backup"])
logger = logging.getLogger(__name__)

ALL_TABLES = [
    ("customers", Customer),
    ("products", Product),
    ("quotations", Quotation),
    ("quotation_items", QuotationItem),
    ("orders", Order),
    ("order_items", OrderItem),
    ("invoices", Invoice),
    ("invoice_items", InvoiceItem),
    ("payments", Payment),
    ("expenses", Expense),
    ("suppliers", Supplier),
    ("purchases", Purchase),
    ("purchase_items", PurchaseItem),
    ("inventory", InventoryItem),
    ("measurements", Measurement),
    ("settings", Setting),
    ("users", User),
    ("user_permissions", UserPermission),
]

DEFAULT_MODULES = [
    "dashboard", "customers", "quotations", "orders", "invoices",
    "payments", "paymentReceipts", "purchase", "suppliers", "products",
    "measurements", "inventory", "expenses", "reports",
    "dailyPaymentStatement", "settings", "backup",
]


async def _export_all(db: AsyncSession) -> dict:
    data = {}
    for table_name, model in ALL_TABLES:
        result = await db.execute(select(model))
        rows = result.scalars().all()
        table_data = [
            {c.key: getattr(row, c.key) for c in model.__table__.columns}
            for row in rows
        ]
        if table_name == "users":
            for row_data in table_data:
                row_data.pop("password_hash", None)
        data[table_name] = table_data
    return data


@router.post("/export")
async def export_backup(db: AsyncSession = Depends(get_db), _user=Depends(require_permission("backup", "export"))):
    data = await _export_all(db)
    json_str = json.dumps(data, default=str, indent=2)
    size = len(json_str.encode())

    backup = Backup(
        type="file",
        created_at=datetime.utcnow(),
        size=size,
        tables=", ".join(data.keys()),
        filename=f"backup-{datetime.utcnow().strftime('%Y%m%d-%H%M%S')}.json",
    )
    db.add(backup)
    await db.commit()

    return Response(
        content=json_str,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{backup.filename}"'},
    )


def _coerce_row(model, row: dict) -> dict:
    coerced = {}
    for col in model.__table__.columns:
        key = col.key
        if key not in row:
            continue
        value = row[key]
        if value is None:
            if not col.nullable and col.server_default is not None:
                continue
            if not col.nullable and col.default is not None and getattr(col.default, "is_scalar", False):
                continue
            coerced[key] = None
            continue
        if not isinstance(value, str):
            coerced[key] = value
            continue
        if isinstance(col.type, DateTime):
            try:
                coerced[key] = datetime.fromisoformat(value)
            except ValueError:
                try:
                    coerced[key] = datetime.fromisoformat(value.replace("Z", "+00:00"))
                except ValueError:
                    coerced[key] = value
        elif isinstance(col.type, Date):
            try:
                coerced[key] = date.fromisoformat(value[:10])
            except ValueError:
                coerced[key] = value
        else:
            coerced[key] = value
    return coerced


def _is_valid_hash(value) -> bool:
    return isinstance(value, str) and len(value) == 60 and value.startswith(("$2a$", "$2b$", "$2y$"))


def _next_free_id(used_ids: set[int]) -> int:
    candidate = 1
    while candidate in used_ids:
        candidate += 1
    return candidate


def _prepare_import_users(rows: list[dict], existing_passwords: dict[str, str]):
    prepared: list[tuple[int | None, dict]] = []
    used_names: set[str] = set()
    used_ids: set[int] = set()

    for row in rows:
        username = str(row.get("username") or "").strip()
        if not username or username in used_names:
            continue
        data = _coerce_row(User, row)
        data.pop("password_hash", None)
        role = str(data.get("role") or "user")
        password_hash = existing_passwords.get(username)
        if not password_hash:
            if role == "admin" or username == settings.INITIAL_ADMIN_USERNAME:
                password_hash = hash_password(settings.INITIAL_ADMIN_PASSWORD)
            else:
                password_hash = hash_password(secrets.token_urlsafe(24))
        data["full_name"] = data.get("full_name") or username
        data["username"] = username
        data["email"] = data.get("email") or ""
        data["password_hash"] = password_hash
        data["role"] = role

        row_id = None
        try:
            if row.get("id") is not None:
                row_id = int(row["id"])
        except (TypeError, ValueError):
            row_id = None
        if row_id is not None and row_id in used_ids:
            row_id = None
        if row_id is not None:
            data["id"] = row_id
            used_ids.add(row_id)
        else:
            data.pop("id", None)
        used_names.add(username)
        prepared.append((row_id, data))

    old_to_new: dict[int, int] = {}
    for row_id, data in prepared:
        if row_id is not None:
            old_to_new[row_id] = data["id"]

    anonymous_ids: list[int] = []
    for row_id, data in prepared:
        if row_id is not None:
            continue
        new_id = _next_free_id(used_ids)
        data["id"] = new_id
        used_ids.add(new_id)
        anonymous_ids.append(new_id)

    return [data for _, data in prepared], old_to_new, anonymous_ids, used_ids


async def _restore_backup(db: AsyncSession, body: dict) -> dict:
    table_map = dict(ALL_TABLES)
    replace_names = {
        name for name in body
        if name in table_map and not (name == "users" and not body[name])
    }

    existing_users = (await db.execute(select(User))).scalars().all()
    existing_passwords = {
        u.username: u.password_hash
        for u in existing_users
        if u.username and _is_valid_hash(u.password_hash)
    }
    existing_admin = next((u for u in existing_users if u.role == "admin"), None)
    if existing_admin is None:
        existing_admin = next((u for u in existing_users if u.username == settings.INITIAL_ADMIN_USERNAME), None)

    inserted_rows = 0
    current_table = "users"

    try:
        for table_name, _model in reversed(ALL_TABLES):
            if table_name in replace_names:
                current_table = table_name
                await db.execute(delete(table_map[table_name]))

        current_table = "users"
        if "users" in replace_names:
            users_to_insert, old_to_new, anonymous_ids, used_ids = _prepare_import_users(
                body["users"], existing_passwords
            )
            if not any(u.get("role") == "admin" for u in users_to_insert):
                if existing_admin is not None:
                    admin_data = {c.key: getattr(existing_admin, c.key) for c in User.__table__.columns}
                    admin_data["password_hash"] = existing_passwords.get(
                        existing_admin.username, existing_admin.password_hash
                    )
                    if admin_data.get("id") in used_ids:
                        admin_data["id"] = _next_free_id(used_ids)
                    used_ids.add(admin_data["id"])
                    users_to_insert.append(admin_data)
                else:
                    admin_username = settings.INITIAL_ADMIN_USERNAME
                    admin_data = {
                        "id": _next_free_id(used_ids),
                        "full_name": "Lucky Aluminium",
                        "username": admin_username,
                        "email": f"{admin_username}@luckyaluminium.local",
                        "phone": "",
                        "password_hash": hash_password(settings.INITIAL_ADMIN_PASSWORD),
                        "status": "active",
                        "role": "admin",
                        "created_at": datetime.utcnow(),
                    }
                    used_ids.add(admin_data["id"])
                    users_to_insert.append(admin_data)
            if users_to_insert:
                await db.execute(insert(User).values(users_to_insert))
                inserted_rows += len(users_to_insert)
            all_users = users_to_insert
        else:
            old_to_new = {u.id: u.id for u in existing_users}
            anonymous_ids = []
            all_users = []

        for table_name, model in ALL_TABLES:
            if table_name in ("users", "user_permissions"):
                continue
            if table_name not in body:
                continue
            rows = body[table_name]
            if not rows:
                continue
            current_table = table_name
            coerced = [_coerce_row(model, r) for r in rows]
            coerced = [c for c in coerced if c]
            if coerced:
                await db.execute(insert(model).values(coerced))
                inserted_rows += len(coerced)

        current_table = "user_permissions"
        if "user_permissions" in replace_names:
            referenced: list[int] = []
            for row in body["user_permissions"]:
                try:
                    uid = int(row.get("user_id"))
                except (TypeError, ValueError):
                    continue
                if uid not in referenced:
                    referenced.append(uid)
            unmapped = [uid for uid in referenced if uid not in old_to_new]
            if anonymous_ids and unmapped:
                if len(unmapped) == len(anonymous_ids):
                    for old_id, new_id in zip(sorted(unmapped), anonymous_ids):
                        old_to_new[old_id] = new_id
                elif len(anonymous_ids) == 1:
                    for old_id in unmapped:
                        old_to_new[old_id] = anonymous_ids[0]

        if "users" in replace_names:
            admin_ids = [u["id"] for u in all_users if u.get("role") == "admin"]
        else:
            admin_ids = [u.id for u in existing_users if u.role == "admin"]
        if "user_permissions" in replace_names:
            for row in body["user_permissions"]:
                try:
                    uid = int(row.get("user_id"))
                except (TypeError, ValueError):
                    continue
                if uid not in old_to_new and len(admin_ids) == 1:
                    old_to_new[uid] = admin_ids[0]
            permissions_to_insert = []
            seen_keys: set[tuple[int, str]] = set()
            for row in body["user_permissions"]:
                try:
                    old_uid = int(row.get("user_id"))
                except (TypeError, ValueError):
                    continue
                new_uid = old_to_new.get(old_uid)
                if new_uid is None:
                    continue
                data = _coerce_row(UserPermission, row)
                module_key = data.get("module_key")
                if not module_key:
                    continue
                key = (new_uid, module_key)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                data["user_id"] = new_uid
                permissions_to_insert.append(data)
            if permissions_to_insert:
                await db.execute(insert(UserPermission).values(permissions_to_insert))
                inserted_rows += len(permissions_to_insert)

        if admin_ids:
            result = await db.execute(
                select(UserPermission.user_id).where(UserPermission.user_id.in_(admin_ids))
            )
            have_permissions = {row[0] for row in result.all()}
            missing_admin_ids = [aid for aid in admin_ids if aid not in have_permissions]
            if missing_admin_ids:
                default_permissions = []
                for admin_id in missing_admin_ids:
                    for module in DEFAULT_MODULES:
                        default_permissions.append({
                            "user_id": admin_id,
                            "module_key": module,
                            "can_view": True,
                            "can_create": True,
                            "can_edit": True,
                            "can_delete": True,
                            "can_print": True,
                            "can_export": True,
                        })
                await db.execute(insert(UserPermission).values(default_permissions))

        await db.commit()
    except Exception as exc:
        await db.rollback()
        logger.exception("Backup import failed while restoring table '%s'", current_table)
        reason = str(getattr(exc, "orig", exc)).splitlines()[0][:200]
        detail = "Import failed: backup is not compatible with this version"
        if current_table:
            detail += f" (table '{current_table}')"
        raise HTTPException(status_code=400, detail=f"{detail}: {reason}")

    return {"rows": inserted_rows, "tables": len(body)}


@router.post("/import")
async def import_backup(request: Request, db: AsyncSession = Depends(get_db), _user=Depends(require_role("admin"))):
    raw = await request.body()
    if len(raw) > 50 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Backup file too large (max 50MB)")

    try:
        body = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(status_code=400, detail="Backup file is not valid JSON")

    if not isinstance(body, dict) or not body:
        raise HTTPException(status_code=400, detail="Backup file must be a JSON object with table data")

    table_map = dict(ALL_TABLES)
    for table_name, rows in body.items():
        if table_name not in table_map:
            raise HTTPException(status_code=400, detail=f"Unknown table in backup: {table_name}")
        if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
            raise HTTPException(status_code=400, detail=f"Table '{table_name}' must be an array of row objects")

    result = await _restore_backup(db, body)
    return {
        "message": f"Restored {result['rows']} rows from backup",
        "success": True,
        "tables": result["tables"],
    }


@router.post("/snapshot", response_model=BackupResponse)
async def create_snapshot(db: AsyncSession = Depends(get_db), _user=Depends(require_permission("backup", "create"))):
    data = await _export_all(db)
    json_str = json.dumps(data, default=str)
    size = len(json_str.encode())

    backup = Backup(
        type="snapshot",
        created_at=datetime.utcnow(),
        size=size,
        tables=", ".join(data.keys()),
        data=json_str,
    )
    db.add(backup)
    await db.commit()
    await db.refresh(backup)
    return backup


@router.get("/snapshots", response_model=list[BackupResponse])
async def list_snapshots(db: AsyncSession = Depends(get_db), _user=Depends(require_permission("backup", "view"))):
    result = await db.execute(select(Backup).order_by(Backup.created_at.desc()))
    return result.scalars().all()


@router.delete("/{backup_id}")
async def delete_snapshot(backup_id: int, db: AsyncSession = Depends(get_db), _user=Depends(require_permission("backup", "delete"))):
    result = await db.execute(select(Backup).where(Backup.id == backup_id))
    backup = result.scalar_one_or_none()
    if not backup:
        raise HTTPException(status_code=404, detail="Backup not found")

    await db.delete(backup)
    await db.commit()
    return {"message": "Backup deleted", "success": True}
