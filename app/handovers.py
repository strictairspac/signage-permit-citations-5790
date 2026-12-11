from fractions import Fraction
import sqlite3

from app.errors import BusinessError, Missing
from app.jsoncodec import dump, integer, load, object_value, text

VARIANTS = ("old", "new")
VARIANT_LABELS = {"old": "旧版", "new": "新版"}
MAX_EVENTS = 5000


def _variant(value):
    if value not in VARIANTS:
        raise BusinessError("variant must be 'old' or 'new'")
    return value


def _bool(value, name):
    if type(value) is not bool:
        raise BusinessError(f"{name} must be boolean")
    return 1 if value else 0


def _sequence(event):
    return integer(event.get("sequence"), "sequence", 1)


def intake_consultations(db, events):
    """登记咨询领取引文的情况，按 id 幂等，按 sequence 单调更新。"""
    if not isinstance(events, list) or not 1 <= len(events) <= MAX_EVENTS:
        raise BusinessError(f"Supply between 1 and {MAX_EVENTS} events")
    accepted, stale, duplicates = [], [], []
    for raw in events:
        event = object_value(raw, "consultation event")
        if set(event) - {"id", "sequence", "variant", "delivered"}:
            raise BusinessError("Consultation event has unknown fields")
        key = text(event.get("id"), "consultation id", 80)
        sequence = _sequence(event)
        variant = _variant(event.get("variant"))
        delivered = _bool(event.get("delivered", False), "delivered")
        row = db.execute("SELECT sequence FROM consultations WHERE id=?", (key,)).fetchone()
        if row is not None and sequence <= row["sequence"]:
            if sequence == row["sequence"]:
                duplicates.append(key)
            else:
                stale.append(key)
            continue
        db.execute(
            "INSERT INTO consultations(id,sequence,variant,delivered) VALUES (?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET sequence=excluded.sequence,"
            "variant=excluded.variant,delivered=excluded.delivered",
            (key, sequence, variant, delivered))
        accepted.append(key)
    return {"accepted": accepted, "stale": stale, "duplicates": duplicates}


def intake_receipts(db, events):
    """登记采用回执。同一回执重复送达只算一张；同一咨询的两张引文回执都保留。"""
    if not isinstance(events, list) or not 1 <= len(events) <= MAX_EVENTS:
        raise BusinessError(f"Supply between 1 and {MAX_EVENTS} events")
    accepted, stale, duplicates = [], [], []
    for raw in events:
        event = object_value(raw, "adoption receipt event")
        if set(event) - {"id", "sequence", "consultation_id", "citation_id"}:
            raise BusinessError("Receipt event has unknown fields")
        key = text(event.get("id"), "receipt id", 80)
        sequence = _sequence(event)
        consultation = text(event.get("consultation_id"), "consultation_id", 80)
        citation = text(event.get("citation_id"), "citation_id", 120)
        if db.execute("SELECT 1 FROM consultations WHERE id=?", (consultation,)).fetchone() is None:
            raise BusinessError("Receipt references an unknown consultation",
                                details={"consultation_id": consultation})
        row = db.execute("SELECT sequence FROM adoption_receipts WHERE id=?", (key,)).fetchone()
        if row is not None and sequence <= row["sequence"]:
            if sequence == row["sequence"]:
                duplicates.append(key)
            else:
                stale.append(key)
            continue
        try:
            db.execute(
                "INSERT INTO adoption_receipts(id,sequence,consultation_id,citation_id) VALUES (?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET sequence=excluded.sequence,"
                "consultation_id=excluded.consultation_id,citation_id=excluded.citation_id",
                (key, sequence, consultation, citation))
        except sqlite3.IntegrityError as error:
            # 同一咨询同一段引文的第二张不同回执属于重复采用，拒绝而不是多算。
            raise BusinessError("The consultation already has a receipt for this citation",
                                details={"consultation_id": consultation, "citation_id": citation}) from error
        accepted.append(key)
    return {"accepted": accepted, "stale": stale, "duplicates": duplicates}


def _variant_reading(db, variant):
    row = db.execute(
        "SELECT COUNT(*) AS consultations,"
        "SUM(CASE WHEN delivered=1 THEN 1 ELSE 0 END) AS delivered "
        "FROM consultations WHERE variant=?", (variant,)).fetchone()
    consultations = row["consultations"] or 0
    delivered = row["delivered"] or 0
    # 采用笔数按“咨询 × 引文”去重计数：同一笔咨询采用两段引文算两笔，
    # 与实收回执一一对应；重复送达的同编号回执已在写入时去重，不会多算。
    adopted = db.execute(
        "SELECT COUNT(*) FROM adoption_receipts r JOIN consultations c ON c.id=r.consultation_id "
        "WHERE c.variant=?", (variant,)).fetchone()[0]
    adopted_consultations = db.execute(
        "SELECT COUNT(DISTINCT c.id) FROM consultations c "
        "JOIN adoption_receipts r ON r.consultation_id=c.id WHERE c.variant=?", (variant,)).fetchone()[0]
    receipts = adopted
    rate = Fraction(adopted, delivered) if delivered else None
    return {"variant": variant, "label": VARIANT_LABELS[variant], "consultations": consultations,
            "delivered": delivered, "adopted": adopted,
            "adopted_consultations": adopted_consultations, "adoption_receipts": receipts,
            "adoption_rate": (rate.numerator / rate.denominator) if rate is not None else None,
            "rate_fraction": ({"numerator": rate.numerator, "denominator": rate.denominator}
                              if rate is not None else None)}


def _reading(db):
    variants = {variant: _variant_reading(db, variant) for variant in VARIANTS}
    if variants["old"]["rate_fraction"] is None or variants["new"]["rate_fraction"] is None:
        difference = None
        leader = None
    else:
        exact = Fraction(variants["new"]["adopted"], variants["new"]["delivered"]) - \
            Fraction(variants["old"]["adopted"], variants["old"]["delivered"])
        difference = exact.numerator / exact.denominator
        leader = "new" if exact > 0 else "old" if exact < 0 else "tie"
    return {
        "variants": variants,
        "rate_difference": {
            "definition": "新版采用率减旧版采用率，按比例计",
            "new_minus_old": difference,
            "exact_fraction": ({"numerator": exact.numerator, "denominator": exact.denominator}
                               if difference is not None else None),
            "leader": leader,
            "leader_label": ({"new": "新版领先", "old": "旧版领先", "tie": "两版持平"}.get(leader)
                             if leader else None),
        },
    }


def effectiveness(db):
    """现有成效查询：实时读数，不绑定交接号。"""
    return _reading(db)


def claim(db, actor, handover_no):
    """领取交接单。同一交接号首次领取时快照当前已入账读数，之后永远读回同一快照。"""
    key = text(handover_no, "handover_no", 80)
    existing = db.execute("SELECT snapshot FROM handovers WHERE handover_no=?", (key,)).fetchone()
    if existing is not None:
        return load(existing["snapshot"])
    snapshot = {"handover_no": key, "actor": actor, **_reading(db)}
    # 并发领取同一交接号时只有一个插入成功，其余读回胜出者的快照，保证读数相同。
    db.execute("INSERT OR IGNORE INTO handovers(handover_no,actor,snapshot) VALUES (?,?,?)",
               (key, actor, dump(snapshot)))
    row = db.execute("SELECT snapshot FROM handovers WHERE handover_no=?", (key,)).fetchone()
    return load(row["snapshot"])


def open_handover(db, handover_no):
    key = text(handover_no, "handover_no", 80)
    row = db.execute("SELECT snapshot FROM handovers WHERE handover_no=?", (key,)).fetchone()
    if row is None:
        raise Missing("Handover does not exist")
    return load(row["snapshot"])


def receipts_for(db, consultation_id):
    key = text(consultation_id, "consultation_id", 80)
    if db.execute("SELECT 1 FROM consultations WHERE id=?", (key,)).fetchone() is None:
        raise Missing("Consultation does not exist")
    rows = db.execute(
        "SELECT r.id,r.consultation_id,r.citation_id,c.variant FROM adoption_receipts r "
        "JOIN consultations c ON c.id=r.consultation_id WHERE r.consultation_id=? "
        "ORDER BY r.id", (key,)).fetchall()
    return {"consultation_id": key,
            "receipt_count": len(rows),
            "receipts": [{"id": row["id"], "citation_id": row["citation_id"], "variant": row["variant"]}
                         for row in rows]}
