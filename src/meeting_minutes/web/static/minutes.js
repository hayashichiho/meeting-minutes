const INDEX = "/api/drafts";
const REFRESH_MS = 15000;
const RECORDING_STATUS = {
  PROCESSING: "処理中",
  NEEDS_REVIEW: "確認待ち",
  FAILED: "処理失敗",
};

async function request(url, options) {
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
  const tab = document.querySelector('[data-tab="minutes"]');
  const list = field("doclist");
  const editor = field("editor");
  let draft = null;
  let draftIndex = new Map();
  let recordings = new Map();
  let selectedId = "";
  let preferredId = "";
  let canPost = false;
  let workerRunning = false;
  let dirty = false;
  let busy = false;

  function message(value) {
    const target = draft ? "saveinfo" : recordings.has(selectedId) ? "upload-message" : "draft-empty";
    field(target).textContent = value;
  }

  function controls() {
    const recording = !draft && recordings.get(selectedId);
    field("draft-content").hidden = !draft;
    field("recording-content").hidden = !recording;
    field("draft-empty").hidden = Boolean(draft || recording);
    field("draft-picker").hidden = list.options.length === 0;
    editor.disabled = busy || !draft;
    list.disabled = busy;
    field("draft-save").disabled = busy || !dirty || !draft;
    field("draft-post").disabled = busy || dirty || !canPost || !draft
      || !draft.revision.startsWith("review-");
    field("upload-send").disabled = busy || !recording || !recording.available;
    if (recording) {
      field("upload").hidden = !recording.available;
      field("upload-id").textContent = recording.id;
      field("recording-heading").textContent = `${displayDate(recording.startsAt)} の録音`;
      let status = RECORDING_STATUS[recording.status];
      if (!status) {
        if (!recording.received) {
          status = "録音待ち";
        } else if (!recording.confirmed) {
          status = "録音時刻の確認待ち";
        } else {
          status = workerRunning ? "自動生成待ち" : "処理ワーカー待ち";
        }
      }
      field("recording-status").textContent = status;
    }
  }

  function finish() {
    busy = false;
    controls();
    if (preferredId && !dirty) refresh();
  }

  function show(next) {
    draft = next;
    dirty = false;
    editor.value = next.text;
    field("title").textContent = `${displayDate(next.startsAt)} の議事録`;
    field("docstatus").textContent = next.revision.startsWith("review-") ? "修正版" : "生成済み";
    field("draft-refresh").hidden = true;
  }

  async function select(id) {
    if (draftIndex.has(id)) {
      show(await request(`${INDEX}?id=${encodeURIComponent(id)}`));
    } else {
      draft = null;
      dirty = false;
      field("upload").reset();
      field("upload-message").textContent = "";
    }
    selectedId = id;
    list.value = id;
  }

  async function refresh() {
    if (busy || panel.hidden) return;
    busy = true;
    const previousPreference = preferredId;
    preferredId = "";
    controls();
    try {
      const index = await request(INDEX);
      canPost = index.canPost;
      workerRunning = index.workerRunning;
      recordings = new Map(index.recordings.map((item) => [item.id, item]));
      draftIndex = new Map(index.drafts.map((item) => [item.id, item]));
      const items = new Map([...recordings, ...draftIndex]);
      const ordered = [...items.values()].sort((a, b) => b.startsAt.localeCompare(a.startsAt));
      list.replaceChildren(...ordered.map((item) => new Option(displayDate(item.startsAt), item.id)));
      if (!items.size) {
        if (!dirty) {
          draft = null;
          selectedId = "";
        }
        message(index.available ? "終了した会議はまだありません．" : "下書きを確認するには --local または --connect で起動してください．");
        return;
      }
      const preferred = preferredId || previousPreference;
      preferredId = "";
      const id = !dirty && items.has(preferred) ? preferred
        : items.has(selectedId) ? selectedId : ordered[0].id;
      list.value = id;
      const currentDraft = draftIndex.get(id);
      if (dirty) {
        if (currentDraft && currentDraft.revision !== draft.revision) {
          field("draft-refresh").hidden = false;
          message("最新版があります．編集中の内容は保持しています．");
        }
      } else if (id !== selectedId || (currentDraft ? !draft || currentDraft.revision !== draft.revision : draft)) {
        await select(id);
        if (draft) message("下書きを表示しました．");
      }
    } catch (error) {
      message(error.message);
    } finally {
      finish();
    }
  }

  async function open(id) {
    if (busy) return;
    if (dirty && !window.confirm("未保存の変更を破棄して，下書きを開きますか？")) {
      list.value = selectedId;
      return;
    }
    busy = true;
    controls();
    try {
      await select(id);
      if (draft) message("下書きを表示しました．");
    } catch (error) {
      list.value = selectedId;
      message(error.message);
    } finally {
      finish();
    }
  }

  async function update(action) {
    if (!draft || busy) return;
    if (action === "post" && !window.confirm("この修正版を確認用 Slack に投稿しますか？")) return;
    busy = true;
    controls();
    try {
      const result = await request(INDEX, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          action, id: draft.id, revision: draft.revision,
          ...(action === "save" ? { text: editor.value } : {}),
        }),
      });
      if (action === "save") {
        show(result);
        message("修正版を保存しました．");
      } else {
        message("確認用 Slack に投稿しました．");
      }
    } catch (error) {
      message(error.message);
    } finally {
      finish();
    }
  }

  field("upload").addEventListener("submit", async (event) => {
    event.preventDefault();
    const recording = recordings.get(selectedId);
    if (busy || !recording || !recording.available) return;
    const file = field("recording-file").files[0];
    if (!file) return;
    const params = new URLSearchParams({
      id: recording.id,
      revision: String(recording.revision),
      extension: file.name.slice(file.name.lastIndexOf(".")),
    });
    busy = true;
    controls();
    message("録音をアップロードしています…");
    try {
      await request(`/api/upload?${params}`, {
        method: "POST",
        headers: { "Content-Type": "application/octet-stream" },
        body: file,
      });
      recording.available = false;
      recording.received = true;
      field("upload").reset();
      message("録音をアップロードしました．");
    } catch (error) {
      message(error.message);
    } finally {
      finish();
    }
  });

  list.addEventListener("change", () => open(list.value));
  editor.addEventListener("input", () => {
    dirty = editor.value !== draft.text;
    message(dirty ? "未保存の変更があります．" : "");
    controls();
  });
  field("draft-refresh").onclick = () => open(selectedId);
  field("draft-save").onclick = () => update("save");
  field("draft-post").onclick = () => update("post");
  tab.addEventListener("click", refresh);
  window.setInterval(refresh, REFRESH_MS);

  return (meetingId) => {
    preferredId = meetingId;
    tab.click();
  };
}
