const STATUS = {
  IN_PROGRESS: "会議中",
  WAITING_RECORDING: "録音待ち",
  PROCESSING: "処理中",
  STORED: "下書き保存済み",
  DRAFT_POSTED: "下書き投稿済み",
  NEEDS_REVIEW: "確認待ち",
  FAILED: "処理失敗",
};

const EDIT_BOXES = ["startbox", "entrybox", "deletebox", "endbox", "endeditbox"];

function localNow() {
  const jst = new Date(Date.now() + 9 * 60 * 60 * 1000);
  return jst.toISOString().slice(0, 19);
}

function displayTime(value) {
  return value ? value.replace("T", " ") : "—";
}

async function meetingRequest(options) {
  const response = await fetch("/api/meeting", options);
  const payload = await response.json();
  if (!response.ok) {
    throw new Error(payload.error || "会議情報を取得できませんでした．");
  }
  return payload.meeting;
}

export function initializeMeeting(onMeetingEnded) {
  const field = (id) => document.getElementById(`sv-${id}`);
  let meeting = null;
  let editingEntry = null;
  let requestInProgress = false;

  function message(text) {
    field("msg").textContent = text;
  }

  function showEditor(id) {
    for (const box of EDIT_BOXES) {
      field(box).hidden = box !== id;
    }
  }

  function addCell(row, value) {
    const cell = row.insertCell();
    cell.textContent = value;
    return cell;
  }

  function historyButton(label, onClick, className = "ghost") {
    const button = document.createElement("button");
    button.textContent = label;
    button.className = className;
    button.addEventListener("click", onClick);
    return button;
  }

  function editPresentation(entry = null) {
    editingEntry = entry ? entry.id : null;
    field("editheading").textContent = entry ? "発表履歴を編集" : "発表履歴を追加";
    field("editname").value = entry ? entry.name : "";
    field("edittime").value = entry ? entry.time : meeting.end || localNow();
    showEditor("entrybox");
    field("editname").focus();
  }

  function renderHistory(live) {
    const body = field("history");
    body.replaceChildren();
    if (!meeting || !meeting.presentations.length) {
      const empty = addCell(body.insertRow(), "発表履歴はありません．");
      empty.colSpan = 3;
      return;
    }
    for (const [index, entry] of meeting.presentations.entries()) {
      const row = body.insertRow();
      addCell(row, entry.time.slice(11)).className = "num";
      const current = live && index === meeting.presentations.length - 1;
      addCell(row, current ? `${entry.name}（発表中）` : entry.name);
      const actions = row.insertCell();
      if (meeting.editable) {
        actions.className = "tools";
        actions.append(
          historyButton("編集", () => editPresentation(entry)),
          historyButton("削除", () => {
            editingEntry = entry.id;
            field("deletetext").textContent = `${entry.name}の発表記録を削除しますか？`;
            showEditor("deletebox");
          }, "ghost remove"),
        );
      }
    }
  }

  function render() {
    const status = meeting && meeting.status;
    const live = status === "IN_PROGRESS";
    const editable = Boolean(meeting && meeting.editable);
    field("state").textContent = meeting ? STATUS[status] : "会議開始前";
    field("starttext").textContent = displayTime(meeting && meeting.start);
    field("startedit").hidden = Boolean(meeting) && !editable;
    field("startedit").textContent = meeting ? "編集" : "開始時刻を手入力";
    field("chair-field").hidden = !meeting;
    field("host").value = meeting && meeting.chair ? meeting.chair : "";
    field("host").disabled = !editable;
    const hasChair = Boolean(meeting && meeting.chair);
    const chairButton = field("hostsave");
    chairButton.hidden = !editable;
    chairButton.textContent = hasChair ? "変更" : "登録";
    chairButton.classList.toggle("primary", !hasChair);
    chairButton.classList.toggle("chair-change", hasChair);
    field("presenter-field").hidden = !live;
    field("add").hidden = !editable;
    field("end").hidden = !live;
    field("next").hidden = live;
    field("ended").hidden = !(meeting && meeting.end);
    field("endtext").textContent = displayTime(meeting && meeting.end);
    field("endedit").hidden = !editable;
    field("recording").hidden = status !== "WAITING_RECORDING" || meeting.uploadMode;
    field("recording-id").textContent = meeting ? meeting.id : "";
    renderHistory(live);
  }

  async function refresh() {
    if (requestInProgress) return;
    requestInProgress = true;
    try {
      meeting = await meetingRequest();
      showEditor(null);
      render();
      message("");
    } catch (error) {
      message(error.message);
    } finally {
      requestInProgress = false;
    }
  }

  async function update(action, details = {}, success = "") {
    if (requestInProgress) return false;
    requestInProgress = true;
    try {
      const target = meeting && action !== "start"
        ? { id: meeting.id, revision: meeting.revision }
        : {};
      const chairDraft = field("host").value;
      const wasEnded = Boolean(meeting && meeting.end);
      meeting = await meetingRequest({
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...target, ...details, action, request_id: crypto.randomUUID() }),
      });
      showEditor(null);
      render();
      if (action !== "chair" && target.id === meeting.id && meeting.editable) {
        field("host").value = chairDraft;
      }
      message(success);
      if (action === "end" || (action === "end_time" && !wasEnded)) {
        onMeetingEnded(meeting.id);
      }
      return true;
    } catch (error) {
      message(error.message);
      return false;
    } finally {
      requestInProgress = false;
    }
  }

  for (const button of document.querySelectorAll("[data-hide]")) {
    button.addEventListener("click", () => { field(button.dataset.hide).hidden = true; });
  }
  field("next").onclick = async () => {
    if (await update("start")) field("speaker").value = "";
  };
  field("startedit").onclick = () => {
    field("startinput").value = meeting ? meeting.start : localNow();
    showEditor("startbox");
  };
  field("startsave").onclick = () => {
    const time = field("startinput").value;
    if (!time) {
      message("会議開始日時を入力してください．");
      return;
    }
    update(meeting ? "start_time" : "start", { time }, "会議開始日時を保存しました．");
  };
  field("hostsave").onclick = () => {
    const label = meeting && meeting.chair ? "変更" : "登録";
    update("chair", { name: field("host").value }, `司会者を${label}しました．`);
  };
  field("speakersave").onclick = async () => {
    if (await update("present", { name: field("speaker").value })) field("speaker").value = "";
  };
  field("add").onclick = () => editPresentation();
  field("entrysave").onclick = () => {
    update("presentation", {
      entry: editingEntry,
      name: field("editname").value,
      time: field("edittime").value,
    }, "発表履歴を保存しました．");
  };
  field("deleteyes").onclick = () => update("delete", { entry: editingEntry }, "発表履歴を削除しました．");
  field("end").onclick = () => showEditor("endbox");
  field("endyes").onclick = () => update("end");
  function editEnd() {
    field("endinput").value = meeting.end || localNow();
    showEditor("endeditbox");
  }
  field("endedit").onclick = editEnd;
  field("endmanual").onclick = editEnd;
  field("endeditsave").onclick = () => {
    update("end_time", { time: field("endinput").value }, "終了日時を保存しました．");
  };

  refresh();
}
