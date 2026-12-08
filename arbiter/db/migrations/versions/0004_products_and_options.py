"""Phase 3.5: item pairs become products with store options

Each item's listing at each store becomes one option. Items are grouped into products
by catalog/product-groups.csv, the file the user approved (spec: Size options). Items
not in the file become a product of their own, keeping their id, with both listings
preferred. A listing shared by several items becomes one option.

Observations move to the option for their item's listing at that store; where a run read
one shared listing more than once, the first read is kept. Ignored notes move to the
option. Evaluations are dropped (rebuild with `arbiter evaluate --all`). Cart plans must
be empty (nothing writes them before Phase 4).

Everything is planned and checked from reads before anything is written; any problem
stops the migration with nothing changed. Counts are checked again afterwards.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-08 10:00:00
"""

import csv
import os
import sys
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = '0004'
down_revision: Union[str, None] = '0003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

STORES = ("amazon", "walmart")
ROLES = ("preferred", "other", "shared")
PROJECT_ROOT = Path(__file__).resolve().parents[4]


class MigrationError(RuntimeError):
    pass


def groups_path() -> Path:
    return Path(os.environ.get("ARBITER_PRODUCT_GROUPS") or PROJECT_ROOT / "catalog" / "product-groups.csv")


def read_groups(path: Path) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = [{k.strip(): (v or "").strip() for k, v in r.items()} for r in csv.DictReader(f)]
    need = {"item_id", "product", "amazon_role", "walmart_role"}
    if rows and not need <= set(rows[0]):
        raise MigrationError(f"{path.name} needs the columns {', '.join(sorted(need))}")
    return rows


@dataclass
class PlannedOption:
    key: tuple[str, str]  # (store, listing_id)
    product_key: int
    size: Decimal
    qty: int
    role: str
    active: bool
    created_at: object
    id: int = 0


@dataclass
class PlannedProduct:
    id: int
    name: str
    item: dict  # the item whose fields the product keeps
    active: bool = True
    options: list[PlannedOption] = field(default_factory=list)


@dataclass
class Plan:
    products: list[PlannedProduct]
    options: list[PlannedOption]
    listing_of: dict[tuple[int, str], tuple[str, str]]  # (item_id, store) -> (store, listing_id)


def plan(items: list[dict], groups: list[dict]) -> Plan:
    """Decide products and options from the items and the approved grouping. Raises MigrationError."""
    by_id = {it["id"]: it for it in items}
    listing = lambda it, store: (store, it["amazon_asin"] if store == "amazon" else it["walmart_item_id"])  # noqa: E731
    size = lambda it, store: Decimal(it["amazon_size"] if store == "amazon" else it["walmart_size"])  # noqa: E731
    errors: list[str] = []

    grouped: dict[str, list[tuple[dict, dict[str, str]]]] = {}
    seen: set[int] = set()
    for n, g in enumerate(groups, start=2):
        try:
            item_id = int(g["item_id"])
        except ValueError:
            errors.append(f"line {n}: item_id {g['item_id']!r} is not a number")
            continue
        if item_id not in by_id:
            errors.append(f"line {n}: no item {item_id}")
            continue
        if item_id in seen:
            errors.append(f"line {n}: item {item_id} is listed twice")
            continue
        seen.add(item_id)
        roles = {s: g[f"{s}_role"].lower() for s in STORES}
        if any(r not in ROLES for r in roles.values()):
            errors.append(f"line {n}: roles must be one of {', '.join(ROLES)}")
            continue
        if not g["product"]:
            errors.append(f"line {n}: product name is empty")
            continue
        grouped.setdefault(g["product"], []).append((by_id[item_id], roles))
    for it in items:
        if it["id"] not in seen:
            grouped.setdefault(f"\0{it['id']}", []).append((it, {s: "preferred" for s in STORES}))

    products: list[PlannedProduct] = []
    options: dict[tuple[str, str], PlannedOption] = {}
    listing_of: dict[tuple[int, str], tuple[str, str]] = {}
    for name, members in grouped.items():
        first = members[0][0]
        prod = PlannedProduct(first["id"], first["name"] if name.startswith("\0") else name, first)
        prod.active = any(bool(m[0]["active"]) for m in members)
        units = {m[0]["size_unit"] for m in members}
        if len(units) > 1:
            errors.append(f"{prod.name}: items {', '.join(str(m[0]['id']) for m in members)} use different units ({', '.join(sorted(units))})")
            continue
        for it, roles in members:
            for store in STORES:
                key = listing(it, store)
                listing_of[(it["id"], store)] = key
                if roles[store] == "shared":
                    continue
                if key in options:
                    other = options[key]
                    where = "this product" if other.product_key == prod.id else f"product {other.product_key}"
                    errors.append(f"{prod.name}: {store} listing {key[1]} (item {it['id']}) is already an option of "
                                  f"{where}; mark it shared")
                    continue
                opt = PlannedOption(key, prod.id, size(it, store), int(it["default_qty"] or 1), roles[store],
                                    bool(it["active"]), it["created_at"])
                options[key] = opt
                prod.options.append(opt)
        for it, roles in members:
            for store in STORES:
                key = listing(it, store)
                if roles[store] == "shared" and (key not in options or options[key].product_key != prod.id):
                    errors.append(f"{prod.name}: item {it['id']} marks its {store} listing {key[1]} shared, "
                                  f"but no other row of this product has it")
        for store in STORES:
            pref = [o for o in prod.options if o.key[0] == store and o.role == "preferred"]
            if len(pref) > 1:
                errors.append(f"{prod.name}: {len(pref)} preferred {store} options ({', '.join(o.key[1] for o in pref)})")
        products.append(prod)

    ids = [p.id for p in products]
    if len(ids) != len(set(ids)):
        errors.append("two products would get the same id")
    if errors:
        raise MigrationError("product grouping refused, nothing changed:\n  " + "\n  ".join(errors))
    planned = sorted(options.values(), key=lambda o: (o.product_key, o.key[0], o.role != "preferred", o.key[1]))
    for n, o in enumerate(planned, start=1):
        o.id = n
    return Plan(sorted(products, key=lambda p: p.id), planned, listing_of)


def _count(conn, table: str) -> int:
    return conn.execute(sa.text(f"SELECT count(*) FROM {table}")).scalar_one()


def upgrade() -> None:
    conn = op.get_bind()
    items = [dict(r._mapping) for r in conn.execute(sa.text("SELECT * FROM items ORDER BY id"))]
    groups: list[dict] = []
    if items:
        path = groups_path()
        if path.exists():
            groups = read_groups(path)
    p = plan(items, groups)

    obs_before = _count(conn, "observations")
    if _count(conn, "cart_plans"):
        raise MigrationError("cart_plans is not empty; this migration expects no cart plans yet")
    option_id = {o.key: o.id for o in p.options}
    opt_of_item = {k: option_id[v] for k, v in p.listing_of.items()}

    # Observations: keep the first read of each option per run.
    obs = conn.execute(sa.text("SELECT id, run_id, item_id, store FROM observations ORDER BY id")).all()
    keep: dict[tuple[int, int], int] = {}
    obs_map: dict[int, int] = {}
    for oid, run_id, item_id, store in obs:
        if (item_id, store) not in opt_of_item:
            raise MigrationError(f"observation {oid} is for item {item_id}, which does not exist")
        opt = opt_of_item[(item_id, store)]
        if (run_id, opt) not in keep:
            keep[(run_id, opt)] = oid
            obs_map[oid] = opt
    removed = len(obs) - len(obs_map)

    ignored = conn.execute(sa.text("SELECT item_id, store, message, created_at FROM ignored_warnings ORDER BY created_at")).all()
    ign: dict[tuple[int, str], object] = {}
    for item_id, store, message, created in ignored:
        opt = opt_of_item.get((item_id, store))
        if opt is not None:
            ign.setdefault((opt, message), created)

    # ---- writes -------------------------------------------------------------------
    op.create_table(
        'products',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(), nullable=False),
        sa.Column('category', sa.String(), nullable=True),
        sa.Column('active', sa.Boolean(), nullable=False),
        sa.Column('size_unit', sa.String(), nullable=False),
        sa.Column('suggest_larger_threshold', sa.String(), nullable=True),
        sa.Column('suggest_smaller_threshold', sa.String(), nullable=True),
        sa.Column('notes', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_table(
        'options',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('product_id', sa.Integer(), nullable=False),
        sa.Column('store', sa.String(), nullable=False),
        sa.Column('listing_id', sa.String(), nullable=False),
        sa.Column('size', sa.String(), nullable=False),
        sa.Column('qty', sa.Integer(), nullable=False),
        sa.Column('role', sa.String(), nullable=False),
        sa.Column('active', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['product_id'], ['products.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('store', 'listing_id', name='uq_options_store_listing'),
    )
    op.create_index('ix_options_product_id', 'options', ['product_id'])
    for prod in p.products:
        it = prod.item
        conn.execute(sa.text(
            "INSERT INTO products (id, name, category, active, size_unit, notes, created_at) "
            "VALUES (:id, :name, :category, :active, :unit, :notes, :created)"),
            dict(id=prod.id, name=prod.name, category=it["category"], active=prod.active,
                 unit=it["size_unit"], notes=it["notes"], created=it["created_at"]))
    for o in p.options:
        conn.execute(sa.text(
            "INSERT INTO options (id, product_id, store, listing_id, size, qty, role, active, created_at) "
            "VALUES (:id, :pid, :store, :lid, :size, :qty, :role, :active, :created)"),
            dict(id=o.id, pid=o.product_key, store=o.key[0], lid=o.key[1], size=str(o.size), qty=o.qty,
                 role=o.role, active=o.active, created=o.created_at))

    # observations: same columns, option_id in place of item_id
    with op.batch_alter_table('observations') as b:
        b.add_column(sa.Column('option_id', sa.Integer(), nullable=True))
    drop = [oid for oid, *_ in obs if oid not in obs_map]
    for oid in drop:
        conn.execute(sa.text("DELETE FROM observations WHERE id = :id"), dict(id=oid))
    for oid, opt in obs_map.items():
        conn.execute(sa.text("UPDATE observations SET option_id = :opt WHERE id = :id"), dict(opt=opt, id=oid))
    with op.batch_alter_table('observations', recreate='always') as b:
        b.drop_index('ix_observations_item_id')
        b.drop_column('item_id')
        b.alter_column('option_id', existing_type=sa.Integer(), nullable=False)
        b.create_foreign_key('fk_observations_option_id', 'options', ['option_id'], ['id'], ondelete='CASCADE')
        b.create_index('ix_observations_option_id', ['option_id'])

    op.drop_table('evaluations')
    op.create_table(
        'evaluations',
        sa.Column('run_id', sa.Integer(), nullable=False),
        sa.Column('product_id', sa.Integer(), nullable=False),
        sa.Column('amazon_option_id', sa.Integer(), nullable=True),
        sa.Column('walmart_option_id', sa.Integer(), nullable=True),
        sa.Column('amazon_effective_unit', sa.String(), nullable=True),
        sa.Column('walmart_effective_unit', sa.String(), nullable=True),
        sa.Column('winner', sa.String(), nullable=True),
        sa.Column('winner_channel', sa.String(), nullable=True),
        sa.Column('edge_pct', sa.String(), nullable=True),
        sa.Column('cross_tier', sa.String(), nullable=True),
        sa.Column('suggest_larger_option_id', sa.Integer(), nullable=True),
        sa.Column('suggest_larger_pct', sa.String(), nullable=True),
        sa.Column('suggest_smaller_option_id', sa.Integer(), nullable=True),
        sa.Column('suggest_smaller_pct', sa.String(), nullable=True),
        sa.Column('hist_percentile', sa.String(), nullable=True),
        sa.Column('hist_tier', sa.String(), nullable=True),
        sa.Column('hist_n', sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(['run_id'], ['runs.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['product_id'], ['products.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['amazon_option_id'], ['options.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['walmart_option_id'], ['options.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['suggest_larger_option_id'], ['options.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['suggest_smaller_option_id'], ['options.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('run_id', 'product_id'),
    )

    op.drop_table('cart_plans')
    op.create_table(
        'cart_plans',
        sa.Column('run_id', sa.Integer(), nullable=False),
        sa.Column('option_id', sa.Integer(), nullable=False),
        sa.Column('store', sa.String(), nullable=False),
        sa.Column('qty', sa.Integer(), nullable=False),
        sa.Column('source', sa.String(), nullable=False),
        sa.Column('added_ok', sa.Boolean(), nullable=True),
        sa.Column('added_at', sa.DateTime(), nullable=True),
        sa.Column('error', sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(['run_id'], ['runs.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['option_id'], ['options.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('run_id', 'option_id'),
    )

    op.drop_table('ignored_warnings')
    op.create_table(
        'ignored_warnings',
        sa.Column('option_id', sa.Integer(), nullable=False),
        sa.Column('message', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['option_id'], ['options.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('option_id', 'message'),
    )
    for (opt, message), created in ign.items():
        conn.execute(sa.text("INSERT INTO ignored_warnings (option_id, message, created_at) VALUES (:o, :m, :c)"),
                     dict(o=opt, m=message, c=created))

    op.drop_table('items')

    # ---- checks ---------------------------------------------------------------------
    got = {t: _count(conn, t) for t in ("products", "options", "observations", "ignored_warnings")}
    want = {"products": len(p.products), "options": len(p.options), "observations": obs_before - removed,
            "ignored_warnings": len(ign)}
    if got != want:
        raise MigrationError(f"counts do not add up after the migration: expected {want}, found {got}")
    if items:
        print(f"Phase 3.5 migration: {len(items)} items became {len(p.products)} products with {len(p.options)} "
              f"options; {obs_before - removed} observations kept, {removed} repeat reads of shared listings removed. "
              f"Run `arbiter evaluate --all` to rebuild evaluations.", file=sys.stderr)


def downgrade() -> None:
    raise NotImplementedError("Phase 3.5 cannot be undone in place; restore the backup taken before the migration")
