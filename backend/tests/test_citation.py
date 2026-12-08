"""引文摘录预览、签收凭据与更正窗口 — 后端业务测试"""
from fastapi.testclient import TestClient
from app.main import app

client = TestClient(app)

# 同一段原文里：强调的站名、写作 &amp; 的连接符、带自定义属性的普通包装
MARKED = (
    "<p>列车晚点，<em>北京站</em> 与 <em>上海站</em> 客流积压 &amp; 退票窗口排长队。</p>"
    '<p>铁路部门 <span data-qa="wrap">提示</span> 旅客改签。</p>'
)

# 更正版：北京站改为普通文字，广州站新增强调 —— 相同文字在两版中角色不同
CORRECTED = (
    "<p>列车晚点，北京站 与 <em>上海站</em> 客流积压 &amp; 退票窗口排长队。</p>"
    '<p>铁路部门 <span data-qa="wrap">提示</span> 旅客改签，<em>广州站</em> 加开临客。</p>'
)


def predict(text=MARKED):
    resp = client.post("/api/triage/predict", json={"text": text})
    assert resp.status_code == 200
    return resp.json()["id"]


def claim(fid):
    resp = client.post(f"/api/triage/{fid}/citation/claim")
    assert resp.status_code == 200
    return resp.json()


class TestCitationPreview:
    def test_original_kept_verbatim(self):
        """提交时的文字和标记逐字保留，预览不得改动原文"""
        fid = predict()
        data = client.get(f"/api/triage/{fid}/citation").json()
        assert data["original"] == MARKED
        assert data["current_version"] == "A"
        assert data["view_version"] == "A"
        assert data["chain_valid"] is True

    def test_claim_returns_receipt_and_is_idempotent(self):
        """签领返回可离线持有的凭据；重复签领同一版本返回同一张凭据"""
        fid = predict()
        first = claim(fid)
        assert first["version"] == "A"
        assert first["token"]
        assert first["content"] == MARKED
        # 强调按段落顺序提取；&amp; 只解码一次
        assert first["emphasis"] == ["北京站", "上海站"]
        assert first["paragraphs"][0].count("&") == 1
        assert "&amp;" not in first["paragraphs"][0]
        # 普通包装只留下文字，自定义属性不进入解析结果
        assert first["paragraphs"][1] == "铁路部门 提示 旅客改签。"
        second = claim(fid)
        assert second["token"] == first["token"]

    def test_receipt_only_path(self):
        """只有签收凭据可读时，仍能按凭据快照完成部分核对"""
        fid = predict()
        receipt = claim(fid)
        data = client.get(f"/api/triage/citation/receipt/{receipt['token']}").json()
        assert data["scope"] == "receipt_only"
        assert data["partial"] is True
        assert data["feedback_id"] == fid
        assert data["content"] == MARKED
        assert data["emphasis"] == ["北京站", "上海站"]
        resp = client.get("/api/triage/citation/receipt/no-such-token")
        assert resp.status_code == 404

    def test_source_only_partial_verify(self):
        """只有来源端可读时，给出部分核对路径，确认方归来源端"""
        fid = predict()
        data = client.get(f"/api/triage/{fid}/citation/verify").json()
        assert data["scope"] == "source_only"
        assert data["partial"] is True
        assert data["confirmation_authority"] == "source"
        assert data["correction_window_open"] is False


class TestCorrectionWindow:
    def test_unclaimed_correction_is_not_signed(self):
        """来源岗在接收端离线时发布更正：未签领的更正当不得已签收"""
        fid = predict()
        claim(fid)
        resp = client.post(
            f"/api/triage/{fid}/citation/publish", json={"content": CORRECTED}
        ).json()
        assert resp["version"] == "B"
        assert resp["claimed"] is False
        data = client.get(f"/api/triage/{fid}/citation").json()
        assert data["correction_window_open"] is True
        assert data["confirmation_authority"] == "receiver"
        assert data["signed_version"] is None
        versions = {v["version"]: v for v in data["versions"]}
        assert versions["A"]["claimed"] is True
        assert versions["B"]["claimed"] is False
        # 原文仍是提交时的文字，预览版本仍停在已签领的 A
        assert data["original"] == MARKED
        assert data["current_version"] == "B"

    def test_sign_with_original_receipt_after_correction(self):
        """经办人只按原凭据交回意见；恢复核对后交代强调效力"""
        fid = predict()
        receipt = claim(fid)
        client.post(f"/api/triage/{fid}/citation/publish", json={"content": CORRECTED})
        resp = client.post(
            f"/api/triage/{fid}/review",
            json={
                "label": "负面",
                "receipt_token": receipt["token"],
                "citation_version": "A",
            },
        )
        assert resp.status_code == 200
        assert resp.json()["signed_version"] == "A"
        data = client.get(
            f"/api/triage/{fid}/citation/verify",
            params={"receipt_token": receipt["token"]},
        ).json()
        assert data["scope"] == "full"
        assert data["signed_version"] == "A"
        # A 版里的强调是正式依据；B 版新增的强调只能留作已阅
        assert data["emphasis"]["formal"] == ["北京站", "上海站"]
        assert data["emphasis"]["read_only"] == ["广州站"]
        assert data["correction_window_open"] is True

    def test_unclaimed_correction_cannot_be_signed(self):
        """未签领的更正不能当作已签收：三条违规路径都被拒绝"""
        fid = predict()
        receipt = claim(fid)
        client.post(f"/api/triage/{fid}/citation/publish", json={"content": CORRECTED})
        # 指定版本却没有凭据
        resp = client.post(
            f"/api/triage/{fid}/review",
            json={"label": "负面", "citation_version": "B"},
        )
        assert resp.status_code == 422
        # 更正窗口开启时不带凭据
        resp = client.post(f"/api/triage/{fid}/review", json={"label": "负面"})
        assert resp.status_code == 422
        # 凭据与声明的版本不符
        resp = client.post(
            f"/api/triage/{fid}/review",
            json={
                "label": "负面",
                "receipt_token": receipt["token"],
                "citation_version": "B",
            },
        )
        assert resp.status_code == 422

    def test_foreign_receipt_rejected(self):
        """签收凭据与本案不符时拒绝签认"""
        f1, f2 = predict(), predict()
        receipt = claim(f1)
        resp = client.post(
            f"/api/triage/{f2}/review",
            json={"label": "负面", "receipt_token": receipt["token"]},
        )
        assert resp.status_code == 404

    def test_claim_correction_then_resign(self):
        """签领更正后重新签认，正式依据切换到新版本"""
        fid = predict()
        claim(fid)
        client.post(f"/api/triage/{fid}/citation/publish", json={"content": CORRECTED})
        receipt_b = claim(fid)
        assert receipt_b["version"] == "B"
        resp = client.post(
            f"/api/triage/{fid}/review",
            json={"label": "负面", "receipt_token": receipt_b["token"]},
        )
        assert resp.json()["signed_version"] == "B"
        data = client.get(f"/api/triage/{fid}/citation").json()
        assert data["correction_window_open"] is False
        assert data["emphasis"]["formal"] == ["上海站", "广州站"]
        assert data["emphasis"]["read_only"] == []

    def test_legacy_review_without_receipt(self):
        """没有凭据流转的旧路径：未开启更正窗口时按当前版本签认"""
        fid = predict()
        resp = client.post(f"/api/triage/{fid}/review", json={"label": "中性"})
        assert resp.status_code == 200
        assert resp.json()["signed_version"] == "A"


class TestSameTextRecords:
    def test_same_text_two_records_stay_independent(self):
        """同文两笔各自按办理编号对应，签认一笔不影响另一笔"""
        first, second = predict(), predict()
        assert first != second
        receipt = claim(first)
        client.post(
            f"/api/triage/{first}/review",
            json={"label": "负面", "receipt_token": receipt["token"]},
        )
        signed = client.get(f"/api/triage/{first}/citation").json()
        other = client.get(f"/api/triage/{second}/citation").json()
        assert signed["reviewed"] == "负面"
        assert signed["signed_version"] == "A"
        assert other["reviewed"] is None
        assert other["signed_version"] is None
        items = {i["id"]: i for i in client.get("/api/triage/recent").json()["items"]}
        assert items[first]["reviewed"] == "负面"
        assert items[first]["signed_version"] == "A"
        assert items[second]["reviewed"] is None

    def test_signed_state_survives_reload(self):
        """保存中断后重新加载，仍能找回原始引用和实际签过的标签"""
        fid = predict()
        receipt = claim(fid)
        client.post(
            f"/api/triage/{fid}/review",
            json={"label": "正面", "receipt_token": receipt["token"]},
        )
        data = client.get(f"/api/triage/{fid}/citation").json()
        assert data["original"] == MARKED
        assert data["reviewed"] == "正面"
        assert data["signed_version"] == "A"
        assert data["signed_content"] == MARKED
        # 重开时用实际签认的引文版本校验强调视图与原文的关联
        assert data["view_version"] == "A"
        assert data["chain_valid"] is True
        assert data["emphasis"]["formal"] == ["北京站", "上海站"]
