/* Creation wizard persistence and asynchronous progress. No API key is stored. */
(function () {
  'use strict';
  let owner = '', restoring = false, saved = false, epoch = 0;
  const watches = new Map();
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  const scope = () => 'dh_creation_draft_v1:' + (SESSION?.username || userName || 'invite');
  const terminal = new Set(['succeeded', 'failed', 'needs_key', 'needs_attention']);

  function fields() {
    return [...wizardOverlay.querySelectorAll('input[id], textarea[id], select[id]')]
      .filter(el => !['password', 'file'].includes(el.type));
  }

  function saveDraft() {
    if (!owner || restoring || owner !== scope()) return false;
    try {
      const values = Object.fromEntries(fields().map(el => [el.id, el.type === 'checkbox' ? el.checked : el.value]));
      sessionStorage.setItem(owner, JSON.stringify({ version: 1, at: Date.now(), step: wizardStep, state: createState, values }));
      saved = true;
    } catch (_) { saved = false; }
    return saved;
  }

  function clearDraft() {
    epoch += 1;
    try { sessionStorage.removeItem(owner || scope()); } catch (_) {}
    $('creationQueuePanel').hidden = true;
    $('creationResumeKey').value = '';
    owner = '';
    saved = false;
  }

  function label(task) {
    if (task.state === 'needs_key' || task.state === 'needs_attention' || task.state === 'failed') {
      return task.error || I18N.t('queue.failed');
    }
    if (task.state === 'succeeded') return I18N.t('queue.completed');
    if (task.stage === 'retrying') return I18N.t('queue.retrying');
    if (task.state === 'queued') return I18N.t('queue.queued', { n: task.queue_position || '…' });
    const stage = task.stage || 'recovering';
    return I18N.t('queue.' + (['waiting_rate_limit', 'generating_prompt', 'generating_images', 'generating_idle', 'generating_talk',
      'transcoding_idle', 'transcoding_talk', 'downloading_images'].includes(stage) ? stage : 'recovering'));
  }

  function showTask(task) {
    $('creationQueuePanel').hidden = false;
    $('creationQueuePanel').querySelector('small').hidden = terminal.has(task.state);
    $('creationQueueStatus').textContent = label(task);
    $('creationQueueControls').hidden = !['failed', 'needs_key', 'connection_lost'].includes(task.state);
    $('creationResumeKey').hidden = task.state !== 'needs_key' && !createState.pendingTask?.usesOwnKey;
    const status = task.kind === 'prompt' ? 'promptStatus' : task.kind === 'videos' ? 'videoStatus' : 'imageStatus';
    setStatus(status, label(task), ['failed', 'needs_key', 'needs_attention'].includes(task.state));
  }

  function applyResult(kind, data) {
    if (data.job_id) createState.promptJobId = data.job_id;
    if (kind === 'prompt') {
      setPromptValue(data.system_prompt || '');
    } else if (kind === 'images') {
      createState.images = data.images || [];
      if (!createState.images.some(img => img.id === createState.selectedImageId)) createState.selectedImageId = '';
      renderImageChoices();
      refreshRegenUi();
    } else {
      createState.videos = data.videos || {};
      createState.videoImageId = data.videos_image_id || '';
      renderVideoPreview();
      refreshVideoUi();
    }
  }

  async function request(url, options = {}) {
    // Every POST here either carries a persisted idempotency key or resumes an
    // existing task. Reusing that exact request makes a lost acknowledgement safe.
    for (let attempt = 0; attempt < 4; attempt++) {
      try {
        const res = await fetch(url, { ...options, headers: { ...headersJson(), ...options.headers } });
        const data = await res.json();
        if (!res.ok) {
          const error = new Error(errMsg(data, I18N.t('queue.failed')));
          error.status = res.status;
          throw error;
        }
        return data;
      } catch (error) {
        if (attempt === 3 || (error.status && error.status < 500)) throw error;
        $('creationQueueStatus').textContent = I18N.t('queue.reconnecting');
        await sleep(500 * 2 ** attempt + Math.random() * 300);
      }
    }
  }

  function watch(taskId) {
    if (watches.has(taskId)) return watches.get(taskId);
    const currentEpoch = epoch;
    const promise = (async () => {
      let failures = 0;
      while (currentEpoch === epoch) {
        let task;
        try {
          const data = await request('/api/create/tasks/' + encodeURIComponent(taskId));
          task = data.task;
          failures = 0;
        } catch (error) {
          if ([401, 403, 404].includes(error.status) || ++failures >= 5) throw error;
          $('creationQueueStatus').textContent = I18N.t('queue.reconnecting');
          await sleep(Math.min(10000, failures * 2000));
          continue;
        }
        if (currentEpoch !== epoch) break;
        createState.lastTask = task;
        showTask(task);
        if (task.state === 'succeeded') {
          applyResult(task.kind, task.result);
          createState.pendingTask = null;
          saveDraft();
          return { res: { ok: true }, data: task.result };
        }
        if (terminal.has(task.state)) {
          if (task.state === 'failed') createState.pendingTask = null;
          saveDraft();
          throw new Error(task.error || I18N.t('queue.failed'));
        }
        saveDraft();
        await sleep(1500);
      }
      throw new Error(I18N.t('queue.reconnecting'));
    })().finally(() => watches.delete(taskId));
    watches.set(taskId, promise);
    return promise;
  }

  async function dispatch(pending) {
    if (!pending.taskId) {
      if (pending.usesOwnKey && !sessionMiniMaxKey) {
        showTask({ kind: pending.kind, state: 'needs_key', error: I18N.t('queue.needs_key') });
        throw new Error(I18N.t('queue.needs_key'));
      }
      const data = await request('/api/create/' + pending.kind, {
        method: 'POST', body: JSON.stringify(pending.payload),
        headers: { Prefer: 'respond-async', 'X-Idempotency-Key': pending.requestKey },
      });
      pending.taskId = data.task_id;
      createState.promptJobId = data.job_id;
      createState.lastTask = data.task;
      showTask(data.task);
      saveDraft();
    }
    return await watch(pending.taskId);
  }

  function connectionError(error, kind) {
    if (!createState.pendingTask) return;
    if (!terminal.has(createState.lastTask?.state)) {
      showTask({ kind, state: 'connection_lost', error: error.message });
      $('creationQueueStatus').textContent = I18N.t('queue.reconnecting');
    }
    saveDraft();
  }

  async function submit(kind, payload) {
    if (createState.pendingTask) throw new Error(I18N.t('queue.pending'));
    owner = scope();
    const pending = { kind, payload, requestKey: crypto.randomUUID(), taskId: '', usesOwnKey: !!sessionMiniMaxKey };
    createState.pendingTask = pending;
    createState.lastTask = null;
    saveDraft(); // Persist idempotency key BEFORE the HTTP request, including a lost 202 response.
    updateWizardBusy();
    showTask({ kind, state: 'queued', queue_position: '…' });
    try { return await dispatch(pending); }
    catch (error) {
      if (!pending.taskId && [400, 401, 403, 404, 409, 429].includes(error.status)) {
        createState.pendingTask = null;
        showTask({ kind, state: 'failed', error: error.message });
        $('creationQueueControls').hidden = true;
      } else connectionError(error, kind);
      saveDraft();
      throw error;
    }
  }

  async function restore() {
    if (owner === scope()) return true;
    owner = scope();
    let draft;
    try { draft = JSON.parse(sessionStorage.getItem(owner)); } catch (_) {}
    if (!draft || draft.version !== 1 || Date.now() - draft.at > 7 * 86400000) return false;
    restoring = true;
    try {
      createState = { ...emptyCreateState(), ...draft.state };
      for (const el of fields()) {
        if (!(el.id in (draft.values || {}))) continue;
        if (el.type === 'checkbox') el.checked = !!draft.values[el.id];
        else el.value = draft.values[el.id];
      }
      wizardStep = Number(draft.step) || firstStep();
      renderImageChoices(); renderVideoPreview(); refreshRegenUi(); updateKnowledgeCount();
      if (createState.systemPrompt) promptHistory.push(createState.systemPrompt);
      if (createState.promptJobId) {
        const data = await request('/api/create/jobs/' + createState.promptJobId);
        if (data.finalized) { resetWizard(); return false; }
        createState.images = data.job.images || [];
        createState.videos = data.job.videos || {};
        createState.videoImageId = data.job.videos_image_id || '';
        if (data.task) {
          createState.lastTask = data.task;
          showTask(data.task);
          if (['queued', 'running', 'needs_key', 'needs_attention'].includes(data.task.state)) {
            createState.pendingTask = { ...(createState.pendingTask || {}), kind: data.task.kind, taskId: data.task.id };
          }
        }
        renderImageChoices(); renderVideoPreview();
      }
      saved = true;
    } catch (error) {
      $('creationQueuePanel').hidden = false;
      $('creationQueueStatus').textContent = I18N.t('queue.restore_failed') + ' ' + error.message;
      if (error.status === 404) {
        createState.promptJobId = ''; createState.images = []; createState.videos = null;
        createState.pendingTask = null; createState.lastTask = null;
      }
    } finally { restoring = false; }
    if (createState.pendingTask && !['needs_key', 'needs_attention'].includes(createState.lastTask?.state)) {
      // Do not make opening the wizard wait for a multi-minute generation job.
      resume(false);
    }
    return true;
  }

  async function resume(explicit = true) {
    const task = createState.lastTask;
    const pending = createState.pendingTask || (task && { kind: task.kind, taskId: task.id });
    if (!pending) return;
    const btn = $('btnResumeCreation');
    createState.pendingTask = pending;
    setBusy(btn, true, I18N.t('queue.recovering'));
    try {
      const key = $('creationResumeKey').value.trim();
      if (key) {
        sessionMiniMaxKey = key;
        $('wizApiKey').value = key;
      }
      if (explicit && pending.taskId && ['needs_key', 'failed'].includes(task?.state)) {
        await request('/api/create/tasks/' + pending.taskId + '/resume', {
          method: 'POST', headers: key ? { 'X-MiniMax-API-Key': key } : {},
        });
      }
      await dispatch(pending);
      if (key) keyValidated = true;
      $('creationResumeKey').value = '';
    } catch (error) {
      connectionError(error, pending.kind);
      setStatus(pending.kind === 'prompt' ? 'promptStatus' : pending.kind === 'videos' ? 'videoStatus' : 'imageStatus', error.message, true);
    } finally { setBusy(btn, false); saveDraft(); }
  }

  let saveTimer;
  wizardOverlay.addEventListener('input', () => { clearTimeout(saveTimer); saveTimer = setTimeout(saveDraft, 200); });
  wizardOverlay.addEventListener('change', saveDraft);
  window.addEventListener('pagehide', saveDraft);
  $('btnResumeCreation').onclick = () => resume(true);
  I18N.onChange(() => { if (createState.lastTask) showTask(createState.lastTask); });
  window.CreationQueueUI = { submit, restore, saveDraft, clearDraft, canRefresh: () => !!createState.pendingTask && saved };
})();
