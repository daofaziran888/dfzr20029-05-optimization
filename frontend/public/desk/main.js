import { $, api, list, action, notify } from "./client.js";

/* 本地持有：最后打开的办件编号与各案的离线签收凭据。
   凭据只认办理编号，同文的另一笔各有自己的凭据。 */
const desk = {
  get selected() {
    const v = localStorage.getItem("desk:selected");
    return v ? Number(v) : null;
  },
  set selected(id) {
    if (id == null) localStorage.removeItem("desk:selected");
    else localStorage.setItem("desk:selected", String(id));
  },
  receipt(id) {
    try {
      return JSON.parse(localStorage.getItem(`desk:receipt:${id}`) || "null");
    } catch {
      return null;
    }
  },
  saveReceipt(r) {
    localStorage.setItem(`desk:receipt:${r.feedback_id}`, JSON.stringify(r));
  },
};

/* 引文消毒：只保留段落 <p> 与强调 <em> 两种语义。
   普通包装就地拆开只留下文字，自定义属性和多余节点一律丢弃；
   HTML 实体由模板解析负责，只解码一次。每次渲染都从存储的原文
   重新构造，绝不把上一次预览后的文本再当原文解码。 */
export function sanitizeCitation(raw) {
  const tpl = document.createElement("template");
  tpl.innerHTML = String(raw ?? "");
  const out = document.createDocumentFragment();
  let paragraph = null;
  const openParagraph = () => {
    if (!paragraph) {
      paragraph = document.createElement("p");
      out.appendChild(paragraph);
    }
    return paragraph;
  };
  const closeParagraph = () => {
    if (paragraph && !paragraph.textContent.trim()) paragraph.remove();
    paragraph = null;
  };
  const inline = (node, target) => {
    for (const child of node.childNodes) {
      if (child.nodeType === Node.TEXT_NODE) {
        if (child.data) target.appendChild(document.createTextNode(child.data));
      } else if (child.nodeType === Node.ELEMENT_NODE) {
        if (child.tagName === "EM") {
          const em = document.createElement("em");
          inline(child, em);
          if (em.childNodes.length) target.appendChild(em);
        } else {
          inline(child, target); // 普通包装只留下文字
        }
      }
      // 注释等其余节点一律丢弃
    }
  };
  const block = (node) => {
    for (const child of node.childNodes) {
      if (child.nodeType === Node.TEXT_NODE) {
        if (child.data.trim())
          openParagraph().appendChild(document.createTextNode(child.data));
      } else if (child.nodeType === Node.ELEMENT_NODE) {
        if (child.tagName === "P") {
          closeParagraph();
          paragraph = document.createElement("p");
          out.appendChild(paragraph);
          inline(child, paragraph);
          closeParagraph();
        } else if (child.tagName === "EM") {
          inline(child, openParagraph());
        } else {
          block(child); // 包装标签透明拆开，段落顺序不变
        }
      }
    }
  };
  block(tpl.content);
  closeParagraph();
  return out;
}

function showPane(name) {
  $("pane-preview").hidden = name !== "preview";
  $("pane-detail").hidden = name !== "detail";
  $("tab-preview").classList.toggle("active", name === "preview");
  $("tab-detail").classList.toggle("active", name === "detail");
}

/* 渲染引用预览：content 只能是存储的原文（签认版或凭据版），
   返回消毒后 DOM 里的强调序列，供与签认记录校验。 */
function renderPreview(content, version) {
  const host = $("citation-preview");
  host.replaceChildren(sanitizeCitation(content));
  $("preview-version").textContent = version ? `版本 ${version}` : "";
  return [...host.querySelectorAll("em")].map((el) => el.textContent);
}

function renderCase(citation, receipt) {
  const id = citation.id;
  $("result").hidden = false;
  $("result").dataset.caseId = String(id);
  $("case-no").textContent = `#${id}`;

  /* 详情视图：逐字原文与判断信息 */
  $("prediction").textContent = citation.reviewed
    ? `已签认 · ${citation.reviewed}${
        citation.signed_version ? `（引文版本 ${citation.signed_version}）` : ""
      }`
    : `${citation.suggested || "证据不足，待人工复核"} · 样本相似度 ${Math.round(
        (citation.score || 0) * 100,
      )}%`;
  $("example").textContent = citation.example
    ? `相近样本：${citation.example}`
    : "没有相同的文本特征";
  $("citation-raw").textContent = citation.original;
  $("label").value = citation.reviewed || citation.suggested || "";
  $("correction-text").value = citation.current_content;
  $("version-line").textContent = [
    `当前版本 ${citation.current_version}`,
    `签认版本 ${citation.signed_version || "未签认"}`,
    `凭据版本 ${receipt ? receipt.version : "无"}`,
    `更正窗口确认方：${citation.confirmation_authority === "receiver" ? "接收端" : "来源端"}`,
  ].join(" ｜ ");

  /* 预览视图：优先按实际签认的引文版本，其次按本机持有的凭据 */
  const signed = citation.signed_version;
  const content =
    citation.signed_content ?? (receipt ? receipt.content : citation.view_content);
  const version = signed ?? (receipt ? receipt.version : citation.view_version);
  const marks = renderPreview(content, version);

  /* 用实际签认的引文版本校验强调视图与逐字原文的关联 */
  const notices = [];
  if (!citation.chain_valid)
    notices.push("引文版本链与提交原文不符，需人工核查");
  if (signed) {
    const formal = citation.emphasis.formal;
    const same =
      formal.length === marks.length && formal.every((m, i) => marks[i] === m);
    if (!same) notices.push("预览强调与签认记录不符，请回到详情核对原文");
  }
  if (receipt) {
    const serverCopy = citation.versions.find((v) => v.version === receipt.version);
    if (serverCopy && serverCopy.content !== receipt.content)
      notices.push("本机凭据快照与来源版本内容不一致，以签认记录为准");
    if (signed && receipt.version !== signed)
      notices.push(
        `本机凭据版本 ${receipt.version} 与签认版本 ${signed} 不同，签认结论仍以 ${signed} 为准`,
      );
  }
  if (citation.correction_window_open)
    notices.push(
      `来源岗已发布更正 ${citation.current_version}（未签领）；签认仍按凭据 ${
        receipt ? receipt.version : "—"
      }`,
    );
  $("claim-correction").hidden = !citation.correction_window_open;
  $("case-notice").hidden = !notices.length;
  $("case-notice").textContent = notices.join("；");

  $("emphasis-line").textContent = signed
    ? `正式依据（签认版本 ${signed} 的获准强调）：${
        citation.emphasis.formal.join("、") || "无"
      }`
    : `尚未签认；预览强调来自版本 ${version}，签认后方可作正式依据`;
  $("readonly-line").textContent = citation.emphasis.read_only.length
    ? `仅作已阅的强调（更正 ${citation.current_version}，未签认）：${citation.emphasis.read_only.join(
        "、",
      )}`
    : "";
}

function renderOffline(id, receipt) {
  $("result").hidden = false;
  $("result").dataset.caseId = String(id);
  $("case-no").textContent = `#${id}`;
  renderPreview(receipt.content, receipt.version);
  $("emphasis-line").textContent = `离线：仅凭签收凭据快照核对（版本 ${receipt.version}），强调暂作临时依据`;
  $("readonly-line").textContent = "";
  $("citation-raw").textContent = receipt.content;
  $("prediction").textContent = "离线，判断信息不可用";
  $("example").textContent = "";
  $("version-line").textContent = `凭据版本 ${receipt.version}（离线快照）`;
  $("claim-correction").hidden = true;
  $("case-notice").hidden = false;
  $("case-notice").textContent =
    "来源端暂不可读：已按本机持有的签收凭据完成部分核对，恢复后再确认哪些强调可作正式依据";
}

let currentId = null;

function openCaseOffline(id, pane) {
  const receipt = desk.receipt(id);
  if (!receipt) {
    notify(`来源端不可达，且本机没有办件 #${id} 的签收凭据，无法核对`, true);
    return;
  }
  currentId = id;
  desk.selected = id;
  renderOffline(id, receipt);
  showPane(pane);
}

async function openCase(id, pane = "preview") {
  currentId = id;
  desk.selected = id;
  try {
    const citation = await api(`/api/triage/${id}/citation`);
    let receipt = desk.receipt(id);
    if (!receipt || !citation.versions.some((v) => v.version === receipt.version)) {
      receipt = await api(`/api/triage/${id}/citation/claim`, {});
      desk.saveReceipt(receipt);
    }
    renderCase(citation, receipt);
    showPane(pane);
  } catch (err) {
    if (String(err.message).includes("反馈不存在")) {
      notify(err.message, true);
      return;
    }
    openCaseOffline(id, pane);
  }
}

function go(id, pane) {
  openCase(id, pane).catch((e) => notify(e.message, true));
}

async function refresh() {
  const data = await api("/api/triage/recent");
  if (!$("label").options.length)
    $("label").replaceChildren(
      new Option("请选择主题", ""),
      ...data.labels.map((t) => new Option(t, t)),
    );
  list(
    data.items,
    (el, row) => {
      el.dataset.caseId = String(row.id);
      const head = document.createElement("p");
      head.className = "case-ref";
      head.textContent = `办件 #${row.id}`;
      const text = document.createElement("p");
      text.textContent = row.text;
      const conclusion = document.createElement("p");
      conclusion.className = "conclusion";
      conclusion.textContent = row.reviewed
        ? `已签认 · ${row.reviewed}${
            row.signed_version ? `（引文版本 ${row.signed_version}）` : ""
          }`
        : `待签认 · 建议 ${row.suggested || "待判断"}`;
      if (row.correction_pending) {
        const badge = document.createElement("span");
        badge.className = "badge warn";
        badge.textContent = `更正 ${row.current_version} 待签领`;
        conclusion.append(" ", badge);
      }
      const previewBtn = document.createElement("button");
      previewBtn.className = "secondary";
      previewBtn.dataset.testid = `preview-${row.id}`;
      previewBtn.textContent = "摘录预览";
      previewBtn.onclick = () => go(row.id, "preview");
      const open = document.createElement("button");
      open.className = "secondary";
      open.dataset.testid = `open-${row.id}`;
      open.textContent = row.reviewed
        ? `查看复核 · ${row.reviewed}`
        : `复核 · ${row.suggested || "待判断"}`;
      open.onclick = () => go(row.id, "detail");
      el.append(head, text, conclusion, previewBtn, open);
    },
    "尚无反馈。",
  );
}

action($("form"), "submit", async () => {
  const item = await api("/api/triage/predict", { text: $("message").value });
  await refresh();
  await openCase(item.id, "detail");
  notify("预测已保存");
});

action($("review"), "submit", async () => {
  if (!$("label").value) throw new Error("请选择确认的主题");
  const receipt = desk.receipt(currentId);
  const payload = { label: $("label").value };
  if (receipt) {
    payload.receipt_token = receipt.token;
    payload.citation_version = receipt.version;
  }
  const res = await api(`/api/triage/${currentId}/review`, payload);
  await refresh();
  await openCase(currentId, "detail");
  notify(`复核已保存（签认引文版本 ${res.signed_version || "—"}），后续判断将使用该样本`);
});

action($("publish"), "submit", async () => {
  const res = await api(`/api/triage/${currentId}/citation/publish`, {
    content: $("correction-text").value,
  });
  await refresh();
  await openCase(currentId, "detail");
  notify(`更正 ${res.version} 已发布，待接收端签领`);
});

$("claim-correction").onclick = async () => {
  if (currentId == null) return;
  try {
    const receipt = await api(`/api/triage/${currentId}/citation/claim`, {});
    desk.saveReceipt(receipt);
    await refresh();
    await openCase(currentId, "preview");
    notify(`已签领更正 ${receipt.version}，请复核后重新签认`);
  } catch (e) {
    notify(e.message, true);
  }
};

$("tab-preview").onclick = () => showPane("preview");
$("tab-detail").onclick = () => showPane("detail");
$("to-detail").onclick = () => showPane("detail");
$("to-sign").onclick = () => {
  showPane("detail");
  $("label").focus();
};

async function init() {
  const params = new URLSearchParams(location.search);
  const paramCase = Number(params.get("case")) || null;
  const paramPane = params.get("pane") === "detail" ? "detail" : "preview";
  try {
    await refresh();
  } catch (err) {
    const saved = paramCase ?? desk.selected;
    if (saved && desk.receipt(saved)) return openCaseOffline(saved, paramPane);
    notify(err.message, true);
    return;
  }
  const saved = paramCase ?? desk.selected;
  if (saved) {
    const exists = [...$("items").children].some(
      (el) => el.dataset && el.dataset.caseId === String(saved),
    );
    if (exists) await openCase(saved, paramCase ? paramPane : "preview");
  }
}
init();
