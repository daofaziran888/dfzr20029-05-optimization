"""TF-IDF 情感分类器：正面/负面/中性 + 低置信度转人工复核 + 反馈重训练。

引文摘录预览：每条反馈的原文就是一份带字面标记的引文。来源岗可以发布
更正版本，接收端签领后离线持有签收凭据；人工签认只按凭据对应的版本
生效，未签领的更正不能当作已签收。核对不要求双端同时在线：只有凭据
或只有来源端可读时，各自都有一条完成部分核对的路径。
"""

from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from math import log, sqrt
import os
from pathlib import Path
import re
import secrets
import sqlite3

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.citation import extract_emphasis, extract_paragraphs

router = APIRouter(prefix="/api/triage", tags=["情感分类"])

# 情感分类样本库：涵盖不同行业的真实舆情表述
SAMPLES = {
    "正面": [
        "新产品发布后市场反响热烈，用户好评如潮",
        "公司财报显示同比增长，利润大幅提升",
        "客服响应速度获得消费者一致认可",
        "品牌形象持续提升，美誉度达到历史新高",
        "公益捐赠活动获得社会各界广泛赞誉",
        "技术创新成果荣获行业大奖，引领发展",
        "员工满意度调查结果优异，团队士气高涨",
        "合作伙伴点赞产品质量和服务水平",
        "产品质量通过国际权威认证，出口额增长",
        "粉丝社群活跃度持续攀升，口碑传播效应明显",
    ],
    "负面": [
        "用户投诉产品质量问题，退货率大幅增加",
        "数据泄露事件引发公众担忧和信任危机",
        "客服投诉激增处理缓慢用户强烈不满",
        "产品缺陷导致安全事故公司紧急召回",
        "高管不当言论引发网络声讨和抵制",
        "虚假宣传被监管部门调查处罚",
        "薪资拖欠引发员工集体维权行动",
        "环保违规被曝光企业形象严重受损",
        "供应链断裂导致交付延迟客户大规模流失",
        "涉及不正当竞争被同行起诉索赔",
    ],
    "中性": [
        "公司发布新产品技术白皮书供行业参考",
        "行业研究报告分析市场格局和发展趋势",
        "企业参加行业展会展示最新解决方案",
        "政策解读分析相关法规对企业的影响",
        "季度市场调研报告发布行业景气指数",
        "技术标准更新企业需调整合规策略",
        "行业论坛讨论数字化转型的实践案例",
        "宏观经济数据公布市场观望情绪浓厚",
        "企业发布可持续发展报告和ESG评级",
        "行业协会换届选举产生新一届理事会",
    ],
}


class SentimentInput(BaseModel):
    text: str = Field(min_length=2, max_length=1500, pattern=r"\S")


class SentimentReview(BaseModel):
    label: str
    confidence_correction: float | None = None
    citation_version: str | None = None
    receipt_token: str | None = None


class CorrectionInput(BaseModel):
    content: str = Field(min_length=2, max_length=1500, pattern=r"\S")


def connect():
    path = Path(os.environ.get("TRIAGE_DB", "runtime/triage.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute(
        "CREATE TABLE IF NOT EXISTS feedback ("
        "id INTEGER PRIMARY KEY, "
        "text TEXT NOT NULL, "
        "suggested TEXT, "
        "score REAL, "
        "example TEXT, "
        "reviewed TEXT, "
        "confidence_correction REAL, "
        "signed_version TEXT)"
    )
    columns = {row["name"] for row in db.execute("PRAGMA table_info(feedback)")}
    if "signed_version" not in columns:
        db.execute("ALTER TABLE feedback ADD COLUMN signed_version TEXT")
    db.execute(
        "CREATE TABLE IF NOT EXISTS citation_version ("
        "id INTEGER PRIMARY KEY, "
        "feedback_id INTEGER NOT NULL, "
        "version TEXT NOT NULL, "
        "content TEXT NOT NULL, "
        "status TEXT NOT NULL, "
        "published_at TEXT NOT NULL, "
        "UNIQUE(feedback_id, version))"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS citation_receipt ("
        "id INTEGER PRIMARY KEY, "
        "feedback_id INTEGER NOT NULL, "
        "version TEXT NOT NULL, "
        "token TEXT NOT NULL UNIQUE, "
        "content TEXT NOT NULL, "
        "claimed_at TEXT NOT NULL, "
        "UNIQUE(feedback_id, version))"
    )
    return db


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _feedback_or_404(db, item_id: int) -> sqlite3.Row:
    row = db.execute("SELECT * FROM feedback WHERE id=?", (item_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "反馈不存在")
    return row


def _versions(db, item_id: int) -> list[dict]:
    return [
        dict(row)
        for row in db.execute(
            "SELECT version, content, status, published_at FROM citation_version "
            "WHERE feedback_id=? ORDER BY id",
            (item_id,),
        )
    ]


def _receipts(db, item_id: int) -> list[dict]:
    return [
        dict(row)
        for row in db.execute(
            "SELECT version, token, content, claimed_at FROM citation_receipt "
            "WHERE feedback_id=? ORDER BY id",
            (item_id,),
        )
    ]


def _ensure_versions(db, item_id: int, text: str) -> list[dict]:
    """历史反馈没有引文版本时，按提交时的原文补建版本 A。"""
    versions = _versions(db, item_id)
    if not versions:
        db.execute(
            "INSERT INTO citation_version(feedback_id, version, content, status, published_at)"
            " VALUES(?,?,?,?,?)",
            (item_id, "A", text, "current", _now()),
        )
        versions = _versions(db, item_id)
    return versions


def _next_version(versions: list[dict]) -> str:
    index = len(versions)
    return chr(ord("A") + index) if index < 26 else f"V{index + 1}"


def _reconcile(db, item_id: int, row: sqlite3.Row) -> dict:
    """汇总版本链、签收凭据与签认状态，给出强调效力的核对结论。

    - 正式依据：实际签认的引文版本里的获准强调；
    - 已阅：只出现在未签认更正里的强调，不能作正式依据；
    - 更正窗口：已有凭据持有人时，当前版本既未签领也未签认即为开启；
    - 确认方由系统决定：有凭据持有人归接收端，否则归来源端。
    """
    versions = _ensure_versions(db, item_id, row["text"])
    receipts = _receipts(db, item_id)
    content_of = {v["version"]: v["content"] for v in versions}
    current = versions[-1]["version"]
    claimed = {r["version"] for r in receipts}
    signed = row["signed_version"]
    window_open = bool(receipts) and current not in claimed and current != signed
    formal = extract_emphasis(content_of[signed]) if signed in content_of else []
    read_only = [mark for mark in extract_emphasis(content_of[current]) if mark not in formal]
    chain_valid = versions[0]["content"] == row["text"]
    if signed:
        chain_valid = chain_valid and signed in content_of
    return {
        "versions": versions,
        "receipts": receipts,
        "content_of": content_of,
        "current": current,
        "claimed": claimed,
        "signed": signed,
        "correction_window_open": window_open,
        "confirmation_authority": "receiver" if receipts else "source",
        "emphasis": {"formal": formal, "read_only": read_only},
        "chain_valid": chain_valid,
    }


def tokens(text):
    chunks = re.findall(r"[㐀-鿿]+|[a-z0-9]+", text.lower())
    return Counter(
        token
        for chunk in chunks
        for token in (
            [chunk]
            if chunk.isascii() or len(chunk) == 1
            else [chunk[i : i + 2] for i in range(len(chunk) - 1)]
        )
    )


def classify(text, examples):
    documents = [tokens(sample) for _, sample in examples]
    frequency = Counter(term for doc in documents for term in doc)

    def vector(counts):
        return {
            t: (1 + log(n)) * (1 + log((1 + len(documents)) / (1 + frequency[t])))
            for t, n in counts.items()
        }

    query = vector(tokens(text))
    query_norm = sqrt(sum(v * v for v in query.values()))
    scores = {}
    for (label, sample), doc in zip(examples, documents):
        vec = vector(doc)
        denom = query_norm * sqrt(sum(v * v for v in vec.values()))
        sim = sum(v * vec.get(t, 0) for t, v in query.items()) / denom if denom else 0
        if label not in scores or sim > scores[label][0]:
            scores[label] = (sim, sample)
    ranked = sorted(scores, key=lambda label: scores[label][0], reverse=True)
    best = ranked[0]
    score, sample = scores[best]
    runner_up = scores[ranked[1]][0] if len(ranked) > 1 else 0.0
    # 情感分类阈值：正面/负面区分度要求更高
    certain = score >= 0.15 and score - runner_up >= 0.04
    return (best if certain else None, round(score, 4), sample if score else None)


def detect_keywords(text, keyword_list):
    """关键词命中检测和加权评分"""
    hits = []
    total_weight = 0.0
    for kw in keyword_list:
        if kw.get("关键词", "") and kw["关键词"] in text:
            try:
                weight = float(kw.get("权重", 1))
            except (ValueError, TypeError):
                weight = 1.0
            hits.append({"keyword": kw["关键词"], "weight": weight, "category": kw.get("所属类别", "")})
            total_weight += weight
    return {"hits": hits, "total_weight": total_weight, "hit_count": len(hits)}


def check_alert_rules(sentiment, score, keyword_hits):
    """预警规则引擎：根据情感和关键词命中判定预警等级"""
    level = "无"
    reasons = []
    # 负面情感+高置信度 → 高级别预警
    if sentiment == "负面" and score >= 0.3:
        level = "高"
        reasons.append("负面情感高置信度")
    # 关键词命中权重高
    if keyword_hits.get("total_weight", 0) >= 2.0:
        if level == "无":
            level = "中"
        elif level == "中":
            level = "高"
        reasons.append(f"关键词命中权重{keyword_hits['total_weight']:.1f}")
    # 低置信度
    if score < 0.15:
        if level == "无":
            level = "低"
        reasons.append("低置信度需人工研判")
    return {"level": level, "reasons": reasons, "need_review": score < 0.15}


@router.post("/predict")
def predict(item: SentimentInput):
    text = item.text.strip()
    if len(text) < 2:
        raise HTTPException(422, "请至少输入两个字符")
    with closing(connect()) as db, db:
        base = [(k, s) for k, samples in SAMPLES.items() for s in samples]
        corpus = {sample: label for label, sample in base}
        for row in db.execute(
            "SELECT text,reviewed FROM feedback WHERE reviewed IS NOT NULL ORDER BY id"
        ):
            corpus[row["text"]] = row["reviewed"]
        sentiment, score, source = classify(text, [(k, s) for s, k in corpus.items()])
        cursor = db.execute(
            "INSERT INTO feedback(text,suggested,score,example) VALUES(?,?,?,?)",
            (text, sentiment, score, source),
        )
        feedback_id = cursor.lastrowid
        # 提交给分类器的原文逐字入库，同时作为引文版本 A，预览不得再改动它
        _ensure_versions(db, feedback_id, text)
        return dict(
            id=feedback_id,
            text=text,
            suggested=sentiment,
            score=score,
            example=source,
            reviewed=None,
            confidence_correction=None,
            signed_version=None,
            current_version="A",
        )


@router.post("/predict/batch")
def predict_batch(texts: list[str]):
    """批量情感分析"""
    results = []
    for text in texts:
        results.append(predict(SentimentInput(text=text)))
    return {"total": len(results), "results": results}


@router.get("/recent")
def recent():
    with closing(connect()) as db, db:
        items = []
        for row in db.execute("SELECT * FROM feedback ORDER BY id DESC LIMIT 50"):
            item = dict(row)
            versions = _ensure_versions(db, item["id"], item["text"])
            claimed = {r["version"] for r in _receipts(db, item["id"])}
            current = versions[-1]["version"]
            item["current_version"] = current
            item["correction_pending"] = (
                bool(claimed) and current not in claimed and current != item.get("signed_version")
            )
            items.append(item)
        # 统计分布
        stats = {"正面": 0, "负面": 0, "中性": 0, "未确定": 0}
        for item in items:
            label = item.get("reviewed") or item.get("suggested") or "未确定"
            if label in stats:
                stats[label] += 1
            else:
                stats["未确定"] += 1
        return {
            "labels": list(SAMPLES),
            "items": items,
            "stats": stats,
            "model_version": "sentiment-v1.0",
        }


@router.get("/citation/receipt/{token}")
def read_receipt(token: str):
    """仅凭签收凭据核对：来源端暂不可读时的部分核对路径。"""
    with closing(connect()) as db:
        receipt = db.execute(
            "SELECT * FROM citation_receipt WHERE token=?", (token,)
        ).fetchone()
        if receipt is None:
            raise HTTPException(404, "签收凭据不存在或已失效")
        content = receipt["content"]
        return dict(
            feedback_id=receipt["feedback_id"],
            version=receipt["version"],
            content=content,
            claimed_at=receipt["claimed_at"],
            emphasis=extract_emphasis(content),
            paragraphs=extract_paragraphs(content),
            scope="receipt_only",
            partial=True,
            message="仅凭签收凭据快照核对；来源端恢复后再确认哪些强调可作正式依据",
        )


@router.get("/{item_id}/citation")
def get_citation(item_id: int):
    """办件引文视图：逐字原文、版本链、签认状态与强调效力。"""
    with closing(connect()) as db, db:
        row = _feedback_or_404(db, item_id)
        state = _reconcile(db, item_id, row)
        content_of = state["content_of"]
        signed = state["signed"]
        view_version = signed if signed in content_of else state["current"]
        return dict(
            id=item_id,
            original=row["text"],
            suggested=row["suggested"],
            score=row["score"],
            example=row["example"],
            reviewed=row["reviewed"],
            confidence_correction=row["confidence_correction"],
            signed_version=signed,
            signed_content=content_of.get(signed) if signed else None,
            view_version=view_version,
            view_content=content_of[view_version],
            current_version=state["current"],
            current_content=content_of[state["current"]],
            versions=[
                dict(
                    version=v["version"],
                    status=v["status"],
                    published_at=v["published_at"],
                    claimed=v["version"] in state["claimed"],
                    content=v["content"],
                )
                for v in state["versions"]
            ],
            receipt_version=state["receipts"][-1]["version"] if state["receipts"] else None,
            emphasis=state["emphasis"],
            correction_window_open=state["correction_window_open"],
            confirmation_authority=state["confirmation_authority"],
            chain_valid=state["chain_valid"],
        )


@router.get("/{item_id}/citation/verify")
def verify_citation(item_id: int, receipt_token: str | None = None):
    """核对签认效力：有凭据按凭据全量核对，无凭据只按来源端部分核对。"""
    with closing(connect()) as db, db:
        row = _feedback_or_404(db, item_id)
        state = _reconcile(db, item_id, row)
        receipt = None
        if receipt_token:
            receipt = db.execute(
                "SELECT * FROM citation_receipt WHERE token=?", (receipt_token,)
            ).fetchone()
            if receipt is None or receipt["feedback_id"] != item_id:
                raise HTTPException(404, "签收凭据不存在或与本案不符")
        elif state["receipts"]:
            receipt = state["receipts"][-1]
        return dict(
            id=item_id,
            scope="full" if receipt else "source_only",
            partial=receipt is None,
            receipt=(
                dict(version=receipt["version"], claimed_at=receipt["claimed_at"])
                if receipt
                else None
            ),
            signed_version=state["signed"],
            current_version=state["current"],
            correction_window_open=state["correction_window_open"],
            confirmation_authority=state["confirmation_authority"],
            emphasis=state["emphasis"],
            message=(
                "已按签收凭据与来源版本完成核对"
                if receipt
                else "来源端可读；未提供签收凭据，已完成部分核对"
            ),
        )


@router.post("/{item_id}/citation/claim")
def claim_citation(item_id: int):
    """接收端签领当前引文版本，返回可离线持有的签收凭据。"""
    with closing(connect()) as db, db:
        row = _feedback_or_404(db, item_id)
        versions = _ensure_versions(db, item_id, row["text"])
        current = versions[-1]
        receipt = db.execute(
            "SELECT * FROM citation_receipt WHERE feedback_id=? AND version=?",
            (item_id, current["version"]),
        ).fetchone()
        if receipt is None:
            token = secrets.token_urlsafe(16)
            db.execute(
                "INSERT INTO citation_receipt(feedback_id, version, token, content, claimed_at)"
                " VALUES(?,?,?,?,?)",
                (item_id, current["version"], token, current["content"], _now()),
            )
            receipt = db.execute(
                "SELECT * FROM citation_receipt WHERE token=?", (token,)
            ).fetchone()
        content = receipt["content"]
        return dict(
            feedback_id=item_id,
            version=receipt["version"],
            token=receipt["token"],
            content=content,
            claimed_at=receipt["claimed_at"],
            emphasis=extract_emphasis(content),
            paragraphs=extract_paragraphs(content),
            message=f"已签领引文版本 {receipt['version']}",
        )


@router.post("/{item_id}/citation/publish")
def publish_correction(item_id: int, item: CorrectionInput):
    """来源岗发布更正：生成新版本，但不代替接收端签领。"""
    with closing(connect()) as db, db:
        row = _feedback_or_404(db, item_id)
        versions = _ensure_versions(db, item_id, row["text"])
        previous = versions[-1]
        version = _next_version(versions)
        db.execute(
            "UPDATE citation_version SET status='superseded' WHERE feedback_id=? AND status='current'",
            (item_id,),
        )
        db.execute(
            "INSERT INTO citation_version(feedback_id, version, content, status, published_at)"
            " VALUES(?,?,?,?,?)",
            (item_id, version, item.content, "current", _now()),
        )
        return dict(
            feedback_id=item_id,
            version=version,
            content=item.content,
            supersedes=previous["version"],
            claimed=False,
            correction_window_open=True,
            message="更正已发布；未签领前不视为已签收",
        )


@router.post("/{item_id}/review")
def review(item_id: int, item: SentimentReview):
    if item.label not in SAMPLES:
        raise HTTPException(422, "未知情感类别")
    with closing(connect()) as db, db:
        row = _feedback_or_404(db, item_id)
        state = _reconcile(db, item_id, row)
        if item.receipt_token:
            receipt = db.execute(
                "SELECT * FROM citation_receipt WHERE token=?", (item.receipt_token,)
            ).fetchone()
            if receipt is None or receipt["feedback_id"] != item_id:
                raise HTTPException(404, "签收凭据不存在或与本案不符")
            if item.citation_version and item.citation_version != receipt["version"]:
                raise HTTPException(422, "经办人只能按原凭据签认，不能改用其他版本")
            signed_version = receipt["version"]
        elif item.citation_version:
            raise HTTPException(422, "未签领的更正不能当作已签收，请先签领再签认")
        elif state["correction_window_open"]:
            raise HTTPException(422, "来源已发布未签领的更正，经办人须按原凭据签认")
        else:
            signed_version = state["current"]
        db.execute(
            "UPDATE feedback SET reviewed=?, confidence_correction=?, signed_version=? WHERE id=?",
            (item.label, item.confidence_correction, signed_version, item_id),
        )
        return dict(
            id=item_id,
            reviewed=item.label,
            original_suggested=row["suggested"],
            original_score=row["score"],
            corrected=(row["suggested"] != item.label),
            signed_version=signed_version,
        )


@router.get("/stats")
def triage_stats():
    """获取分类统计概览"""
    with closing(connect()) as db:
        total = db.execute("SELECT COUNT(*) as cnt FROM feedback").fetchone()["cnt"]
        reviewed = db.execute(
            "SELECT COUNT(*) as cnt FROM feedback WHERE reviewed IS NOT NULL"
        ).fetchone()["cnt"]
        low_confidence = db.execute(
            "SELECT COUNT(*) as cnt FROM feedback WHERE score < 0.15 AND suggested IS NOT NULL"
        ).fetchone()["cnt"]
        return {
            "total_predictions": total,
            "reviewed_count": reviewed,
            "low_confidence_count": low_confidence,
            "review_rate": round(reviewed / total * 100, 1) if total else 0,
            "classification_labels": list(SAMPLES.keys()),
        }
