(() => {
  const list = document.querySelector("#proposal-list");
  const detail = document.querySelector("#proposal-detail");
  const message = document.querySelector("#proposal-message");
  const when = (value) => value ? new Date(value).toLocaleString() : "";
  const humanKind = (kind) => kind.replaceAll("_", " ");
  let commentAudio = null;

  // Spoken comment, recorded in the page like the capture app's Record screen.
  function setupCommentRecorder() {
    const start = document.querySelector("#record-comment");
    const stop = document.querySelector("#stop-comment");
    const discard = document.querySelector("#discard-comment");
    const preview = document.querySelector("#comment-preview");
    const status = document.querySelector("#comment-recording-status");
    let recorder = null;
    let stream = null;

    function show(blob) {
      if (preview.src) URL.revokeObjectURL(preview.src);
      preview.removeAttribute("src");
      preview.hidden = !blob;
      discard.hidden = !blob;
      if (blob) preview.src = URL.createObjectURL(blob);
    }

    start.addEventListener("click", async () => {
      if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) {
        status.textContent = "Audio recording is not available in this browser.";
        return;
      }
      try {
        stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        const mimeType = ["audio/mp4", "audio/webm"].find((type) => MediaRecorder.isTypeSupported(type));
        recorder = new MediaRecorder(stream, mimeType ? { mimeType } : undefined);
        const chunks = [];
        recorder.addEventListener("dataavailable", (event) => {
          if (event.data.size) chunks.push(event.data);
        });
        recorder.addEventListener("stop", () => {
          const type = recorder.mimeType || chunks[0]?.type || "audio/mp4";
          const blob = new Blob(chunks, { type: type.startsWith("audio/") ? type : "audio/mp4" });
          commentAudio = blob.size ? blob : null;
          show(commentAudio);
          status.textContent = commentAudio ? "Spoken comment ready." : "Nothing was recorded.";
          stream?.getTracks().forEach((track) => track.stop());
          stream = null;
          recorder = null;
          start.disabled = false;
          stop.disabled = true;
        });
        recorder.start();
        start.disabled = true;
        stop.disabled = false;
        status.textContent = "Recording…";
      } catch (_error) {
        stream?.getTracks().forEach((track) => track.stop());
        stream = null;
        status.textContent = "Could not access the microphone. Check microphone permission and try again.";
      }
    });
    stop.addEventListener("click", () => {
      if (recorder?.state === "recording") recorder.stop();
    });
    discard.addEventListener("click", () => {
      commentAudio = null;
      show(null);
      status.textContent = "";
    });
    return () => {
      commentAudio = null;
      show(null);
      status.textContent = "";
    };
  }
  let clearCommentAudio = () => {};

  async function loadList() {
    const status = document.querySelector("#proposal-filter").value;
    const response = await fetch(`/v1/proposals?status=${encodeURIComponent(status)}`);
    if (!response.ok) throw new Error("Could not load proposals.");
    const payload = await response.json();
    list.replaceChildren();
    if (!payload.proposals.length) {
      message.textContent = "No proposals to show.";
      return;
    }
    message.textContent = "";
    for (const proposal of payload.proposals) {
      const item = document.createElement("li");
      const link = document.createElement("a");
      link.href = `/proposals/${encodeURIComponent(proposal.proposal_id)}`;
      link.textContent = `${humanKind(proposal.kind)}: ${proposal.reason}`;
      const state = document.createElement("span");
      state.textContent = ` — ${proposal.status}${proposal.proposed_at ? ` · ${when(proposal.proposed_at)}` : ""}`;
      item.append(link, state);
      list.append(item);
    }
  }

  function localDateTime(value) {
    const date = new Date(value);
    const local = new Date(date.getTime() - date.getTimezoneOffset() * 60000);
    return local.toISOString().slice(0, 16);
  }

  // Web links always open; other schemes only when the deployment lists them
  // (an app on the device that opens its own session links).
  const linkSchemes = fetch("/capture-settings.json")
    .then((response) => (response.ok ? response.json() : {}))
    .then((settings) => new Set(["http:", "https:", ...(settings.session_link_schemes || []).map((scheme) => `${scheme}:`)]))
    .catch(() => new Set(["http:", "https:"]));

  // A session reference opens as a link when its scheme is allowed, and is
  // always shown with a copy button so it can be opened by hand.
  async function setSessionLink(fieldSelector, linkSelector, value, label) {
    const field = document.querySelector(fieldSelector);
    const link = document.querySelector(linkSelector);
    const text = field.querySelector(".session-ref");
    const copy = field.querySelector(".copy-session");
    field.hidden = true;
    link.hidden = true;
    link.removeAttribute("href");
    if (!value) return;
    let allowed = false;
    try {
      const sessionUrl = new URL(value);
      if ((await linkSchemes).has(sessionUrl.protocol)) {
        link.href = sessionUrl.href;
        if (label) link.textContent = label;
        link.hidden = false;
        allowed = true;
      }
    } catch (_) {
      // Not a URL: shown as text only.
    }
    text.textContent = value;
    text.hidden = allowed;
    copy.hidden = !navigator.clipboard;
    copy.onclick = async () => {
      try {
        await navigator.clipboard.writeText(value);
        copy.textContent = "Copied";
      } catch (_) {
        copy.textContent = "Copy failed";
      }
    };
    field.hidden = false;
  }

  // One select per list the runner offers; the remembered choice wins, then the
  // runner's default, then the first entry.
  function choiceField(labelText, id, choices, remembered, fallback) {
    const label = document.createElement("label");
    label.htmlFor = id;
    label.textContent = labelText;
    const select = document.createElement("select");
    select.id = id;
    for (const choice of choices) {
      const option = document.createElement("option");
      option.value = choice;
      option.textContent = choice;
      select.append(option);
    }
    select.value = [remembered, fallback].find((value) => choices.includes(value)) ?? choices[0];
    return [label, select];
  }

  function runnerOptions(name, runner, index, last) {
    const group = document.createElement("fieldset");
    group.className = "runner-options";
    group.dataset.runner = name;
    const legend = document.createElement("legend");
    legend.textContent = `Run with ${runner.label || name}`;
    group.append(legend);
    const pickers = {};
    for (const [key, labelText, choices, fallback] of [
      ["model", "Model", runner.models || [], runner.default_model],
      ["effort", "Effort", runner.efforts || [], runner.default_effort],
    ]) {
      if (!choices.length) continue;
      const [label, select] = choiceField(labelText, `runner-${key}-${index}`, choices, last?.[key], fallback);
      group.append(label, select);
      pickers[key] = select;
    }
    return [group, pickers];
  }

  async function loadDetail() {
    const id = detail.dataset.proposalId || location.pathname.split("/").pop();
    detail.dataset.proposalId = id;
    const response = await fetch(`/v1/proposals/${encodeURIComponent(id)}`);
    if (!response.ok) throw new Error(response.status === 404 ? "Proposal not found." : "Could not load proposal.");
    const proposal = await response.json();
    document.querySelector("#proposal-content").hidden = false;
    document.querySelector("#proposal-kind").textContent = humanKind(proposal.kind);
    document.querySelector("#proposal-status").textContent = `Status: ${proposal.status}`;
    document.querySelector("#proposal-reason").textContent = proposal.reason;
    document.querySelector("#proposal-text").textContent = proposal.content;
    const captureField = document.querySelector("#capture-link-field");
    const notePathField = document.querySelector("#note-path-field");
    if (proposal.capture_url) {
      document.querySelector("#capture-link").href = proposal.capture_url;
      captureField.hidden = false;
      notePathField.hidden = true;
    } else {
      captureField.hidden = true;
      notePathField.hidden = false;
      document.querySelector("#note-path").textContent = proposal.note_path || "Unknown";
    }
    setSessionLink(
      "#proposer-session-field",
      "#proposer-session-link",
      proposal.proposer_session_ref,
      "Open proposer session",
    );
    setSessionLink(
      "#runner-session-field",
      "#runner-session-link",
      proposal.runner_session_ref,
      "Open run session",
    );

    const resultField = document.querySelector("#result-field");
    const resultLink = document.querySelector("#result-link");
    resultField.hidden = !proposal.result_note_path;
    resultLink.removeAttribute("href");
    if (proposal.result_note_path) {
      resultLink.href = `obsidian://open?file=${encodeURIComponent(proposal.result_note_path)}`;
    }
    const runError = document.querySelector("#run-error");
    runError.hidden = !proposal.run_error;
    runError.textContent = proposal.run_error || "";

    const reminderField = document.querySelector("#reminder-time-field");
    const reminderTime = document.querySelector("#reminder-time");
    reminderField.hidden = proposal.kind !== "reminder";
    reminderTime.value = proposal.proposed_at && proposal.status !== "expired"
      ? localDateTime(proposal.proposed_at)
      : "";
    reminderTime.required = proposal.kind === "reminder" && proposal.status === "expired";
    const history = document.querySelector("#proposal-history");
    history.replaceChildren();
    for (const comment of proposal.comments) {
      const item = document.createElement("li");
      item.textContent = `${comment.comment_type} · ${when(comment.created_at)}: ${comment.text}`;
      history.append(item);
    }

    const runners = Object.entries(proposal.runners || {});
    const available = runners.filter(([, runner]) => runner.available === true);
    const runnable = proposal.kind !== "reminder";
    const retry = proposal.status === "failed" && runnable;
    const active = proposal.status === "pending" || proposal.status === "expired" || retry;
    const form = document.querySelector("#proposal-decision");
    form.hidden = !active;
    if (!active) return;

    const controls = document.querySelector("#runner-controls");
    const choiceMessage = document.querySelector("#runner-choice-message");
    const approvePlain = document.querySelector("#approve-plain");
    const skip = document.querySelector("#skip-proposal");
    const revise = document.querySelector("#revise-proposal");
    // With no runner plug-in there is nothing to run: approving only records the decision.
    const recordOnly = runnable && runners.length === 0 && !retry;
    choiceMessage.hidden = !runnable || available.length > 0;
    choiceMessage.textContent = !choiceMessage.hidden
      ? (recordOnly
        ? "No runner plug-in is configured, so approving only records your decision."
        : "No runner is currently available.")
      : "";
    approvePlain.hidden = retry || !(proposal.kind === "reminder" || recordOnly);
    skip.hidden = proposal.status !== "pending" || retry;
    revise.hidden = proposal.status !== "pending" || retry;

    controls.replaceChildren();
    form.querySelectorAll(".runner-action").forEach((button) => button.remove());
    const pickers = new Map();
    if (runnable) {
      available.forEach(([name, runner], index) => {
        const [group, picked] = runnerOptions(name, runner, index, proposal.last_runner_options?.[name]);
        if (Object.keys(picked).length) {
          controls.append(group);
          pickers.set(name, picked);
        }
        const button = document.createElement("button");
        button.type = "submit";
        button.name = "action";
        button.value = retry ? "retry" : "approve";
        button.className = "runner-action";
        button.dataset.runner = name;
        button.textContent = `${retry ? "Retry" : "Approve"} with ${runner.label || name}`;
        skip.before(button);
      });
    }

    form.onsubmit = async (event) => {
      event.preventDefault();
      const submitter = event.submitter;
      const action = submitter.value;
      const runnerName = submitter.dataset.runner;
      const body = new FormData();
      body.set("action", action);
      body.set("comment", document.querySelector("#proposal-comment").value);
      if (runnerName) {
        body.set("runner", runnerName);
        const picked = pickers.get(runnerName) || {};
        if (picked.model) body.set("model", picked.model.value);
        if (picked.effort) body.set("effort", picked.effort.value);
      }
      if (commentAudio) {
        body.set("audio", commentAudio, `comment.${commentAudio.type.includes("webm") ? "webm" : "m4a"}`);
      }
      if (action === "approve" && proposal.kind === "reminder" && reminderTime.value) {
        body.set("proposed_at", new Date(reminderTime.value).toISOString());
      }
      const buttons = form.querySelectorAll('button[type="submit"]');
      buttons.forEach((button) => { button.disabled = true; });
      try {
        const result = await fetch(`/v1/proposals/${encodeURIComponent(id)}/decision`, { method: "POST", body });
        if (!result.ok) throw new Error(await result.text() || "Could not save decision.");
        const saved = await result.json();
        clearCommentAudio();
        if (action === "revise" && saved.proposal_id) {
          location.assign(`/proposals/${encodeURIComponent(saved.proposal_id)}`);
          return;
        }
        message.textContent = !runnerName
          ? "Decision saved."
          : retry
            ? "Retry started."
            : "Run started.";
        await loadDetail();
      } catch (error) {
        message.textContent = error.message;
        buttons.forEach((button) => { button.disabled = false; });
      }
    };
  }

  if (list) {
    document.querySelector("#proposal-filter").addEventListener("change", () => loadList().catch((error) => { message.textContent = error.message; }));
    loadList().catch((error) => { message.textContent = error.message; });
  } else if (detail) {
    clearCommentAudio = setupCommentRecorder();
    loadDetail().catch((error) => { message.textContent = error.message; });
  }
})();
