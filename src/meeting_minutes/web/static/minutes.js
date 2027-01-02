const INDEX = "/api/drafts";
const REFRESH_MS = 15000;

async function request(url, data) {
  const options = data ? {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  } : {};
  const response = await fetch(url, options);
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "議事録を扱えませんでした．");
  return result;
}

function displayDate(value) {
  return value.slice(0, 16).replace("T", " ");
}

export function initializeMinutes() {
  const field = (id) => document.getElementById(`sv-${id}`);
  const panel = field("minutes");
  const list = field("doclist");
  const editor = field("editor");
  let draft = null;
  let canPost = false;
  let dirty = false;
  let busy = false;

  function message(value) {
    field("saveinfo").textContent = value;
  }

  function controls() {
    editor.disabled = busy || !draft;
    list.disabled = busy;
    field("draft-save").disabled = busy || !dirty || !draft;
    field("draft-post").disabled = busy || dirty || !canPost || !draft
      || !draft.revision.startsWith("review-");
  }

  function show(next) {
    draft = next;
    dirty = false;
    editor.value = next.text;
    const when = displayDate(next.startsAt);
    field("title").textContent = `${when} の議事録`;
    field("docstatus").textContent = next.revision.startsWith("review-") ? "修正版" : "生成済み";
    field("draft-refresh").hidden = true;
    list.value = next.id;
  }

  function load(id) {
    return request(`${INDEX}?id=${encodeURIComponent(id)}`);
  }

  async function refresh() {
    if (busy || panel.hidden) return;
    busy = true;
    controls();
    try {
      const index = await request(INDEX);
      canPost = index.canPost;
      if (!index.available || !index.drafts.length) {
        message(index.available ? "保存済みの下書きはまだありません．" : "下書きを確認するには --connect で起動してください．");
        return;
      }
      const selected = index.drafts.find((item) => draft && item.id === draft.id);
      list.replaceChildren(...index.drafts.map((item) => new Option(displayDate(item.startsAt), item.id)));
      if (selected) list.value = selected.id;
      if (dirty && selected && selected.revision !== draft.revision) {
        field("draft-refresh").hidden = false;
        message("最新版があります．編集中の内容は保持しています．");
      } else if (!dirty && (!selected || selected.revision !== draft.revision)) {
        show(await load((selected || index.drafts[0]).id));
        message("下書きを表示しました．");
      }
    } catch (error) {
      message(error.message);
    } finally {
      busy = false;
      controls();
    }
  }

  async function open(id) {
    if (busy) return;
    if (dirty && !window.confirm("未保存の変更を破棄して，下書きを開きますか？")) {
      list.value = draft.id;
      return;
    }
    busy = true;
    controls();
    try {
      show(await load(id));
      message("下書きを表示しました．");
    } catch (error) {
      if (draft) list.value = draft.id;
      message(error.message);
    } finally {
      busy = false;
      controls();
    }
  }

  async function update(action) {
    if (!draft || busy) return;
    if (action === "post" && !window.confirm("この修正版を確認用 Slack に投稿しますか？")) return;
    busy = true;
    controls();
    try {
      const result = await request(INDEX, {
        action, id: draft.id, revision: draft.revision,
        ...(action === "save" ? { text: editor.value } : {}),
      });
      if (action === "save") {
        show(result);
        message("修正版を gabor に保存しました．");
      } else {
        message("確認用 Slack に投稿しました．");
      }
    } catch (error) {
      message(error.message);
    } finally {
      busy = false;
      controls();
    }
  }

  list.addEventListener("change", () => open(list.value));
  editor.addEventListener("input", () => {
    dirty = editor.value !== draft.text;
    message(dirty ? "未保存の変更があります．" : "");
    controls();
  });
  field("draft-refresh").onclick = () => open(draft.id);
  field("draft-save").onclick = () => update("save");
  field("draft-post").onclick = () => update("post");
  document.querySelector('[data-tab="minutes"]').addEventListener("click", refresh);
  window.setInterval(refresh, REFRESH_MS);
}
