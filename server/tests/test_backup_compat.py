import asyncio
import copy
import json
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import settings
from models import Base
from models.customer import Customer
from models.order import Order, OrderItem
from models.product import Product
from models.setting import Setting
from models.user import User, UserPermission
from routers.backup import DEFAULT_MODULES, _export_all, _restore_backup
from utils.auth import hash_password, verify_password

ADMIN_PW = "CurrentPass123"
OLD_PW = "OldPassword123"


async def _create_db(path: Path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{path.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, maker


async def _seed_admin(maker, password=ADMIN_PW, username="admin"):
    async with maker() as db:
        admin = User(
            full_name="Lucky Aluminium",
            username=username,
            email=f"{username}@luckyaluminium.local",
            phone="",
            password_hash=hash_password(password),
            status="active",
            role="admin",
        )
        db.add(admin)
        await db.flush()
        for module in DEFAULT_MODULES:
            db.add(UserPermission(user_id=admin.id, module_key=module))
        await db.commit()
        return admin.id


async def _build_legacy_export(tmp: Path) -> dict:
    engine, maker = await _create_db(tmp / "source.db")
    async with maker() as db:
        admin = User(
            full_name="Old Admin",
            username="admin",
            email="admin@luckyaluminium.local",
            phone="",
            password_hash=hash_password(OLD_PW),
            status="active",
            role="admin",
        )
        db.add(admin)
        await db.flush()
        for module in DEFAULT_MODULES:
            db.add(UserPermission(user_id=admin.id, module_key=module))
        customer = Customer(
            code="CUS-0001",
            name="BABO ALUMINUM",
            mobile="03449892599",
            city="MINGORA",
            previous_balance=82376,
        )
        db.add(customer)
        await db.flush()
        product = Product(
            code="D41-1-1",
            name="D41",
            category="Purchased",
            color="white",
            size="18",
            gaze="1.2",
            unit="pcs",
            base_price=183,
            extra_charges=0,
            active=True,
        )
        db.add(product)
        await db.flush()
        order = Order(
            number="ORD-0001",
            customer_id=customer.id,
            customer_name=customer.name,
            order_date=datetime(2026, 9, 20, 10, 0, 0),
            subtotal=1000,
            discount_percent=5,
            hardware_charges=10,
            extra_charges=20,
            total=1000,
            previous_balance=500,
            grand_total=1500,
            status="pending",
        )
        db.add(order)
        await db.flush()
        db.add(OrderItem(
            order_id=order.id,
            product_id=product.id,
            product_name="D41",
            color="white",
            size="18",
            gaze="1.2",
            item_type="window",
            width=4,
            height=5,
            quantity=1,
            unit_price=1000,
            amount=1000,
        ))
        db.add(Setting(key="companyName", value="NEW LUCKY ALUMINUM PK"))
        await db.commit()
        export = await _export_all(db)
    await engine.dispose()
    return json.loads(json.dumps(export, default=str))


def _oldest_format(export: dict) -> dict:
    body = copy.deepcopy(export)
    for user in body["users"]:
        user.pop("password_hash", None)
        user.pop("id", None)
    legacy_columns = {
        "customers": ["previous_balance"],
        "products": ["color", "size", "gaze", "extra_charges"],
        "orders": ["discount_percent", "hardware_charges", "extra_charges", "previous_balance", "grand_total"],
        "order_items": ["color", "size", "gaze"],
        "quotations": ["discount_percent", "hardware_charges", "extra_charges", "previous_balance"],
        "quotation_items": ["color", "size", "gaze", "pricing_mode"],
        "purchase_items": ["color", "size", "gaze", "width_ft", "height_ft", "sale_price"],
        "inventory": ["color", "size", "gaze", "sale_price"],
        "users": ["phone"],
    }
    for table, columns in legacy_columns.items():
        for row in body.get(table, []):
            for column in columns:
                row.pop(column, None)
    for row in body["customers"]:
        row["legacy_unknown_field"] = "ignored"
    return body


async def run_cases():
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        export = await _build_legacy_export(tmp)
        assert all("password_hash" not in u for u in export["users"])
        assert all("id" in u for u in export["users"])

        cases = []

        v1 = copy.deepcopy(export)
        for user in v1["users"]:
            user["password_hash"] = hash_password(OLD_PW)
        cases.append(("v1-initial-with-hash-and-id", v1))

        v2 = copy.deepcopy(export)
        for user in v2["users"]:
            user.pop("password_hash", None)
        cases.append(("v2-hardened-id-present", v2))

        v3 = copy.deepcopy(v2)
        for user in v3["users"]:
            user.pop("id", None)
        cases.append(("v3-id-stripped", v3))

        cases.append(("v3-oldest-schema-columns", _oldest_format(v3)))

        v_nulls = copy.deepcopy(v3)
        for row in v_nulls["customers"]:
            row["previous_balance"] = None
        for row in v_nulls["products"]:
            row["extra_charges"] = None
        for row in v_nulls["orders"]:
            row["discount_percent"] = None
            row["previous_balance"] = None
        cases.append(("v3-explicit-nulls-on-new-columns", v_nulls))

        for index, (name, body) in enumerate(cases):
            engine, maker = await _create_db(tmp / f"target-{index}.db")
            try:
                await _seed_admin(maker)
                async with maker() as db:
                    result = await _restore_backup(db, copy.deepcopy(body))
                    assert result["rows"] > 0, name
                    admin = (await db.execute(select(User).where(User.username == "admin"))).scalar_one()
                    perms = (await db.execute(select(func.count()).select_from(UserPermission).where(UserPermission.user_id == admin.id))).scalar_one()
                    assert verify_password(ADMIN_PW, admin.password_hash), f"{name}: current admin password must survive"
                    assert not verify_password(OLD_PW, admin.password_hash), f"{name}: old password hash must not be imported"
                    assert admin.role == "admin", name
                    assert perms == len(DEFAULT_MODULES), f"{name}: expected default admin permissions, got {perms}"
                    customer = (await db.execute(select(Customer).where(Customer.code == "CUS-0001"))).scalar_one()
                    assert customer.name == "BABO ALUMINUM", name
                    assert float(customer.previous_balance or 0) >= 0, name
                    product = (await db.execute(select(Product).where(Product.code == "D41-1-1"))).scalar_one()
                    assert product.name == "D41", name
                    order = (await db.execute(select(Order).where(Order.number == "ORD-0001"))).scalar_one()
                    assert order.number == "ORD-0001", name
                    if name == "v3-explicit-nulls-on-new-columns":
                        assert float(customer.previous_balance) == 0, name
                        assert float(product.extra_charges) == 0, name
                        assert float(order.discount_percent) == 0, name
                        assert float(order.previous_balance) == 0, name
                    elif name == "v3-oldest-schema-columns":
                        assert product.color is None, name
                        assert float(product.extra_charges) == 0, name
                        assert float(customer.previous_balance) == 0, name
                    else:
                        assert float(order.grand_total) == 1500, name
                        assert float(customer.previous_balance) == 82376, name
                    settings_row = (await db.execute(select(Setting).where(Setting.key == "companyName"))).scalar_one()
                    assert settings_row.value == "NEW LUCKY ALUMINUM PK", name
            finally:
                await engine.dispose()
            cases[index] = (name, None)

        engine, maker = await _create_db(tmp / "partial.db")
        keep_admin_id = await _seed_admin(maker)
        async with maker() as db:
            keep_customer = Customer(code="CUS-KEEP", name="KEEP ME", mobile="")
            db.add(keep_customer)
            await db.flush()
            keep_product = Product(code="KEEP-1", name="KEEP PRODUCT", category="Misc", unit="pcs", base_price=1, active=True)
            db.add(keep_product)
            await db.flush()
            db.add(Order(number="ORD-KEEP", customer_id=keep_customer.id, customer_name=keep_customer.name, order_date=datetime(2026, 10, 1), subtotal=55, total=55, grand_total=55, status="pending"))
            db.add(Setting(key="oldSetting", value="keep-or-replace"))
            await db.commit()

            partial = {
                "customers": [{
                    "id": 10, "code": "CUS-0009", "name": "PARTIAL CUSTOMER", "mobile": "0300",
                    "created_at": "2026-10-14 05:15:40.031541", "previous_balance": "120.00",
                }],
                "settings": [{"key": "companyName", "value": "PARTIAL CO"}],
                "users": [{"full_name": "Old Admin", "username": "admin", "email": "a@b.c", "role": "admin"}],
            }
            await _restore_backup(db, partial)

            assert (await db.execute(select(func.count()).select_from(Customer))).scalar_one() == 1
            replaced_customer = (await db.execute(select(Customer).where(Customer.code == "CUS-0009"))).scalar_one()
            assert replaced_customer.name == "PARTIAL CUSTOMER"
            kept_orders = (await db.execute(select(Order).where(Order.number == "ORD-KEEP"))).scalars().all()
            assert len(kept_orders) == 1, "tables missing from a partial backup must not be wiped"
            kept_products = (await db.execute(select(Product).where(Product.code == "KEEP-1"))).scalars().all()
            assert len(kept_products) == 1, "products not present in backup must remain"
            admin = (await db.execute(select(User).where(User.id == keep_admin_id))).scalar_one()
            assert verify_password(ADMIN_PW, admin.password_hash)
            perms = (await db.execute(select(func.count()).select_from(UserPermission).where(UserPermission.user_id == keep_admin_id))).scalar_one()
            assert perms == len(DEFAULT_MODULES), "older backups without user_permissions must keep existing permissions"
        await engine.dispose()

        engine, maker = await _create_db(tmp / "perm-map.db")
        await _seed_admin(maker)
        async with maker() as db:
            body = {
                "users": [{"full_name": "Old Admin", "username": "admin", "email": "a@b.c", "role": "admin"}],
                "user_permissions": [
                    {"id": 1, "user_id": 7, "module_key": "customers", "can_view": True, "can_create": False,
                     "can_edit": False, "can_delete": False, "can_print": False, "can_export": False},
                ],
                "customers": [{"id": 1, "code": "CUS-1", "name": "X", "mobile": ""}],
            }
            await _restore_backup(db, body)
            admin = (await db.execute(select(User).where(User.username == "admin"))).scalar_one()
            perm = (await db.execute(select(UserPermission).where(UserPermission.user_id == admin.id, UserPermission.module_key == "customers"))).scalar_one()
            assert perm.can_view is True and perm.can_create is False, "stripped user ids must remap to permissions"
        await engine.dispose()

        engine, maker = await _create_db(tmp / "no-admin-target.db")
        async with maker() as db:
            await _restore_backup(db, {
                "users": [{"full_name": "Old Admin", "username": "admin", "email": "a@b.c", "role": "admin"}],
                "customers": [{"id": 1, "code": "CUS-1", "name": "X", "mobile": ""}],
            })
            admin = (await db.execute(select(User).where(User.username == "admin"))).scalar_one()
            assert verify_password(settings.INITIAL_ADMIN_PASSWORD, admin.password_hash)
            perms = (await db.execute(select(func.count()).select_from(UserPermission).where(UserPermission.user_id == admin.id))).scalar_one()
            assert perms == len(DEFAULT_MODULES)
        await engine.dispose()

        engine, maker = await _create_db(tmp / "no-admin-in-backup.db")
        await _seed_admin(maker)
        async with maker() as db:
            await _restore_backup(db, {
                "users": [{"full_name": "Staff", "username": "staff", "email": "s@b.c", "role": "user"}],
                "customers": [{"id": 1, "code": "CUS-1", "name": "X", "mobile": ""}],
            })
            admin = (await db.execute(select(User).where(User.username == "admin"))).scalar_one()
            assert admin.role == "admin" and verify_password(ADMIN_PW, admin.password_hash)
            staff = (await db.execute(select(User).where(User.username == "staff"))).scalar_one()
            assert not verify_password(ADMIN_PW, staff.password_hash)
            assert not verify_password("admin123", staff.password_hash)
        await engine.dispose()

        engine, maker = await _create_db(tmp / "no-users-key.db")
        await _seed_admin(maker)
        async with maker() as db:
            await _restore_backup(db, {"customers": [{"id": 1, "code": "CUS-1", "name": "X", "mobile": ""}]})
            admin = (await db.execute(select(User).where(User.username == "admin"))).scalar_one()
            assert verify_password(ADMIN_PW, admin.password_hash)
        await engine.dispose()

        engine, maker = await _create_db(tmp / "utf8-bom-null-created.db")
        await _seed_admin(maker)
        async with maker() as db:
            body = {
                "customers": [{"id": 1, "code": "CUS-1", "name": "X", "mobile": "", "created_at": None}],
                "users": [{"id": 5, "full_name": "Old Admin", "username": "admin", "email": "a@b.c",
                           "role": "admin", "created_at": None, "password_hash": hash_password(OLD_PW)}],
            }
            raw = json.dumps(body).encode("utf-8-sig")
            parsed = json.loads(raw.decode("utf-8-sig"))
            await _restore_backup(db, parsed)
            customer = (await db.execute(select(Customer).where(Customer.code == "CUS-1"))).scalar_one()
            assert customer.created_at is not None
            admin = (await db.execute(select(User).where(User.username == "admin"))).scalar_one()
            assert admin.id == 5 and verify_password(ADMIN_PW, admin.password_hash)
        await engine.dispose()

    print("All backup compatibility tests passed")


if __name__ == "__main__":
    asyncio.run(run_cases())
