/* Schema-only account interactions. No installed module code runs in this panel. */
(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.EarUserModules = factory().mount;
})(typeof window !== 'undefined' ? window : globalThis, function () {
  'use strict';
  const ROOT = '/v1/user-modules';
  const NAME = '[a-z][a-z0-9_]{0,54}';
  const UUID = '[a-f0-9]{8}-[a-f0-9]{4}-[47][a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}';
  const moduleId = new RegExp(`^${NAME}$`), jobId = new RegExp(`^${UUID}$`);
  const detailRoute = new RegExp(`^${ROOT}/${NAME}$`);
  const settingsRoute = new RegExp(`^${ROOT}/${NAME}/settings$`);
  const jobsRoute = new RegExp(`^${ROOT}/${NAME}/jobs$`);
  const jobRoute = new RegExp(`^${ROOT}/${NAME}/jobs/${UUID}$`);
  const record = value => value !== null && typeof value === 'object' && !Array.isArray(value);
  const revision = value => Number.isSafeInteger(value) && value > 0;
  const states = new Map([
    ['queued','已排队'], ['processing','任务状态：处理中'], ['blocked','已阻塞（结果未确认）'], ['succeeded','已完成']
  ]);
  const errors = new Map([
    ['revision_mismatch','设置已在其他位置修改。请重新读取设置，再决定是否重新编辑。'],
    ['revision_exhausted','已达修订上限，无法再保存设置。'],
    ['request_id_conflict','此任务编号已用于不同内容。请刷新任务后核对。'],
    ['queue_full','任务队列已满，请稍后再试。'],
    ['history_full','任务历史已满，无法提交。'],
    ['json_too_large','内容过大。请缩短输入后再试。'],
    ['invalid_input','输入不符合模块要求。'],
    ['job_not_found','未找到此任务。'],
    ['store_unavailable','此模块的数据暂不可用。'],
    ['storage_unavailable','暂时无法验证存储连接。']
  ]);
  const errorText = error => errors.get(error?.code) ?? ({
    403:'当前账号无权执行此操作。', 404:'当前账号无法使用此模块或操作。', 413:'内容过大。'
  }[error?.status] ?? '操作未能确认，请稍后重试。');

  function allows(method, path) {
    if (typeof path !== 'string' || /[^a-z0-9_/-]/.test(path)) return false;
    if (method === 'GET') return path === ROOT || detailRoute.test(path) || jobsRoute.test(path) || jobRoute.test(path);
    if (method === 'PUT') return settingsRoute.test(path);
    return method === 'POST' && jobsRoute.test(path);
  }

  function transport(win, getToken, authFailure) {
    return async (scope, method, path, body) => {
      if (!allows(method,path) || (method === 'GET' ? body !== undefined : typeof body !== 'string')) {
        throw Error('Unexpected personal module request');
      }
      const signal = win.AbortSignal.any([scope,win.AbortSignal.timeout(15000)]);
      signal.throwIfAborted();
      const token = getToken();
      if (typeof token !== 'string' || !/^[A-Za-z0-9_-]{43}$/.test(token)) throw {status:401};
      const headers = {Accept:'application/json', Authorization:'Bearer ' + token};
      if (body !== undefined) headers['Content-Type'] = 'application/json';
      const response = await win.fetch(path, {method,headers,body,signal,mode:'same-origin',redirect:'error',
        credentials:'omit',cache:'no-store',referrerPolicy:'no-referrer'});
      signal.throwIfAborted();
      if (response.status === 401) { authFailure(); throw {status:401}; }
      if (!response.ok) {
        const data = await response.json().catch(() => null);
        signal.throwIfAborted();
        throw {status:response.status, code:errors.has(data?.code) ? data.code : undefined};
      }
      const data = await response.json();
      signal.throwIfAborted();
      return data;
    };
  }

  function valueOk(spec, value) {
    if (spec.type === 'boolean') return typeof value === 'boolean';
    if (spec.type === 'string') {
      if (typeof value !== 'string' || /[\uD800-\uDFFF]/u.test(value)) return false;
      const length = [...value].length;
      return length >= (spec.min_length ?? 0) && length <= (spec.max_length ?? 512);
    }
    return (spec.type === 'integer' ? Number.isSafeInteger(value) : Number.isFinite(value)) &&
      value >= (spec.min ?? -Infinity) && value <= (spec.max ?? Infinity);
  }
  function fields(schema) {
    if (!record(schema) || Object.keys(schema).length > 16) throw Error('Invalid field schema');
    return Object.entries(schema).map(([key,spec]) => {
      if (!moduleId.test(key) || !record(spec) || !['string','integer','number','boolean'].includes(spec.type) ||
          typeof spec.label !== 'string' || typeof spec.description !== 'string') throw Error('Invalid field');
      return [key,spec];
    });
  }
  function settingsOk(data, specs) {
    return revision(data?.revision) && record(data.values) && Object.keys(data.values).length === specs.length &&
      specs.every(([key,spec]) => Object.hasOwn(data.values,key) && valueOk(spec,data.values[key]));
  }
  // Large integral JS numbers must stay floating-point on the wire for a `number` field.
  function encodeFields(specs, values) {
    return '{' + specs.map(([key,spec]) => {
      const value = values[key];
      const json = spec.type === 'number' && Number.isInteger(value) && !Number.isSafeInteger(value)
        ? value.toExponential() : JSON.stringify(value);
      return JSON.stringify(key) + ':' + json;
    }).join(',') + '}';
  }
  function summaryOk(job) {
    return typeof job?.request_id === 'string' && jobId.test(job.request_id) && states.has(job.state);
  }
  function jobOk(job, id) {
    return summaryOk(job) && job.request_id === id && (job.state !== 'succeeded' || record(job.result));
  }

  function mount(win, content, getToken, authFailure) {
    const doc = win.document, send = transport(win,getToken,authFailure);
    let page = null;
    function el(tag, id, text) {
      const node = doc.createElement(tag);
      if (id) node.id = id;
      if (text !== undefined) node.textContent = text;
      return node;
    }
    function button(id, text, onClick) {
      const node = el('button',id,text);
      node.type = onClick ? 'button' : 'submit';
      if (onClick) node.addEventListener('click',onClick);
      return node;
    }
    function status(id) {
      const node = el('p',id,'');
      node.setAttribute('role','status'); node.className = 'subtle';
      return node;
    }
    function wipe(slot) {
      for (const node of slot.querySelectorAll('input,textarea,select')) node.value = '';
      for (const node of slot.querySelectorAll('pre')) node.textContent = '';
      slot.replaceChildren();
    }
    function fieldForm(id, specs, values, submitLabel) {
      const form = el('form',id), group = el('fieldset');
      form.method = 'post'; form.autocomplete = 'off'; form.noValidate = true;
      const controls = new Map();
      specs.forEach(([key,spec], index) => {
        const row = el('div'); row.className = 'personal-field';
        const fieldId = `${id}-field-${index}`;
        const label = el('label',null,spec.label), help = el('p',fieldId + '-help',spec.description);
        label.htmlFor = fieldId; help.className = 'subtle';
        let control;
        if (spec.type === 'boolean') {
          control = el('select',fieldId);
          for (const [value,text] of [['','请选择'],['true','是'],['false','否']]) {
            const option = el('option',null,text); option.value = value; control.append(option);
          }
        } else if (spec.type === 'string') {
          control = el('textarea',fieldId); control.rows = 2; control.spellcheck = false;
        } else {
          control = el('input',fieldId); control.type = 'number'; control.step = spec.type === 'integer' ? '1' : 'any';
          if (spec.min !== undefined) control.min = spec.min;
          if (spec.max !== undefined) control.max = spec.max;
        }
        const original = values?.[key];
        control.value = original === undefined ? '' : String(original);
        const shown = control.value;
        control.dataset.fieldKey = key;
        control.setAttribute('aria-describedby',help.id);
        row.append(label,help,control); group.append(row);
        controls.set(key,{control, original, shown});
      });
      const submit = button(id + '-submit',submitLabel);
      group.append(submit); form.append(group);
      function collect(message) {
        const data = Object.create(null);
        for (const [key,spec] of specs) {
          const {control,original,shown} = controls.get(key), raw = control.value;
          let value;
          if (spec.type === 'string') value = raw === shown && original !== undefined ? original : raw;
          else if (spec.type === 'boolean') {
            if (raw === 'true' || raw === 'false') value = raw === 'true';
          } else if (raw !== '') value = Number(raw);
          if (!valueOk(spec,value)) {
            const bounds = spec.type === 'string' ? `（${spec.min_length ?? 0}–${spec.max_length ?? 512} 个字符）`
              : spec.min !== undefined || spec.max !== undefined ? `（${spec.min ?? '不限'} 至 ${spec.max ?? '不限'}）` : '';
            message.textContent = `请检查「${spec.label}」的输入${bounds}。`;
            control.focus(); return null;
          }
          data[key] = value;
        }
        return encodeFields(specs,data);
      }
      function setValues(data) {
        for (const [key,entry] of controls) {
          entry.original = data[key]; entry.control.value = String(data[key]); entry.shown = entry.control.value;
        }
      }
      return {form,group,submit,collect,setValues};
    }

    const pending = new Map(); // Unconfirmed submissions for the current signed-in account.

    function show() {
      if (page !== null) return;
      const controller = new win.AbortController(), signal = controller.signal;
      let detail = null, listing = false;
      const listStatus = status('user-modules-list-status');
      const select = el('select','user-modules-select'), label = el('label',null,'选择模块');
      label.htmlFor = select.id;
      const detailSlot = el('div','user-modules-detail');
      const reload = button('user-modules-refresh','刷新模块列表',() => void list());
      let available = new Map();
      function closeDetail() {
        detail?.abort(); detail = null;
        wipe(detailSlot);
      }
      function active() { return !signal.aborted; }
      function pick() {
        closeDetail();
        if (active() && available.has(select.value)) void open(select.value);
      }
      select.addEventListener('change',pick);
      content.append(label,select,reload,listStatus,detailSlot);
      page = {close() { controller.abort(); closeDetail(); available.clear(); }};

      async function list() {
        if (!active() || listing) return;
        listing = true;
        reload.disabled = select.disabled = true;
        const selected = select.value;
        listStatus.textContent = '正在读取模块列表…';
        try {
          const data = await send(signal,'GET',ROOT);
          if (!active()) return;
          if (!Array.isArray(data?.items)) throw Error('Invalid module list');
          available = new Map(data.items.filter(item => typeof item?.module_id === 'string' &&
            moduleId.test(item.module_id) && typeof item?.name === 'string').map(item => [item.module_id,item.name]));
          const placeholder = el('option',null,'请选择'); placeholder.value = '';
          select.replaceChildren(placeholder);
          for (const [id,name] of available) {
            const option = el('option',null,name); option.value = id; select.append(option);
          }
          select.value = available.has(selected) ? selected : '';
          if (selected && !select.value) closeDetail();
          listStatus.textContent = available.size ? '' : '此账号暂无可用模块。';
        } catch (error) {
          if (active()) listStatus.textContent = errorText(error);
        } finally {
          if (active()) {
            listing = false; reload.disabled = false; select.disabled = !available.size;
          }
        }
      }

      async function open(id) {
        const current = detail = new win.AbortController();
        const scope = win.AbortSignal.any([signal,current.signal]);
        const path = `${ROOT}/${id}`;
        const live = () => !scope.aborted && detail === current;
        const title = el('h3',null,available.get(id)), info = status('user-modules-detail-status');
        const read = button('user-modules-reload-detail','重新读取模块详情',() => { if (live()) pick(); });
        info.textContent = '正在读取模块详情…'; read.disabled = true;
        detailSlot.append(title,read,info);
        try {
          const data = await send(scope,'GET',path);
          if (!live()) return;
          if (data?.module_id !== id || typeof data.name !== 'string' || typeof data.description !== 'string') throw Error('Invalid module');
          const settingsFields = fields(data.settings_fields);
          const jobFields = data.job_fields === null ? null : fields(data.job_fields);
          if (settingsFields.length ? !settingsOk(data.settings,settingsFields) : data.settings !== null) throw Error('Invalid settings');
          if (!Array.isArray(data.jobs)) throw Error('Invalid jobs');
          title.textContent = data.name;
          const description = el('p',null,data.description);
          const meta = el('p',null,[data.category,data.version].filter(value => typeof value === 'string').join(' · '));
          meta.className = 'subtle';
          title.after(description,meta);
          if (settingsFields.length) settingsPane(settingsFields,data.settings);
          if (jobFields !== null) jobsPane(jobFields,data);
          info.textContent = '';
        } catch (error) {
          if (live()) info.textContent = errorText(error);
        } finally {
          if (live()) read.disabled = false;
        }

        function card(title) {
          const node = el('section'); node.className = 'settings-panel';
          node.append(el('h4',null,title)); detailSlot.append(node);
          return node;
        }
        function settingsPane(specs, initial) {
          const node = card('个人设置');
          const label = el('p','user-modules-settings-revision',`修订 ${initial.revision}`);
          const message = status('user-modules-settings-status');
          const form = fieldForm('user-modules-settings-form',specs,initial.values,'保存设置');
          let rev = initial.revision, busy = false, reloadRequired = false;
          node.append(label,form.form,message);
          form.form.addEventListener('submit', async event => {
            event.preventDefault();
            if (!live() || busy || reloadRequired) return;
            const values = form.collect(message);
            if (values === null) return;
            busy = form.group.disabled = true; message.textContent = '正在保存设置…';
            try {
              const data = await send(scope,'PUT',path + '/settings',`{"expected_revision":${rev},"values":${values}}`);
              if (!live()) return;
              if (!settingsOk(data,specs)) throw Error('Invalid saved settings');
              rev = data.revision; label.textContent = `修订 ${rev}`; form.setValues(data.values);
              message.textContent = '设置已保存。';
            } catch (error) {
              if (!live()) return;
              const unknown = !error?.status || error.status === 408 || error.status >= 500;
              reloadRequired = unknown || error.code === 'revision_mismatch' || error.code === 'revision_exhausted';
              message.textContent = errorText(error) + (unknown ? '请先重新读取设置，确认是否已保存。' : '');
            } finally {
              if (live()) { busy = form.group.disabled = false; form.submit.disabled = reloadRequired; }
            }
          });
        }

        function jobsPane(specs, data) {
          const node = card('任务');
          const note = el('p',null,'任务状态不代表工作进程在线。此处只显示该账号可见的状态与结果。');
          const form = fieldForm('user-modules-job-form',specs,null,
            typeof data.job_label === 'string' ? data.job_label : '提交任务');
          const submission = status('user-modules-job-submit-status');
          const retry = button('user-modules-job-retry','重试同一任务',() => void submit(pending.get(id)));
          const refresh = button('user-modules-jobs-refresh','刷新任务',() => void refreshJobs());
          const listMessage = status('user-modules-jobs-status'), list = el('ul','user-modules-jobs');
          list.setAttribute('aria-label','任务列表');
          const jobSlot = el('div','user-modules-job-detail'), jobMessage = status('user-modules-job-status');
          const jobResult = el('pre','user-modules-job-result'); jobResult.hidden = true;
          jobSlot.append(jobMessage,jobResult);
          node.append(note,form.form,retry,submission,refresh,listMessage,list,jobSlot);
          let selected = null, reading = null, refreshing = false, submitting = false;
          let jobs = data.jobs.filter(summaryOk);
          function paintJobs() {
            list.replaceChildren();
            if (!jobs.length) listMessage.textContent = '暂无任务。';
            for (const {request_id: requestId,state} of jobs) {
              const li = el('li'), row = button(null,`${states.get(state)} · ${requestId}`,() => void lookup(requestId));
              row.dataset.requestId = requestId;
              if (selected === requestId) row.setAttribute('aria-current','true');
              li.append(row); list.append(li);
            }
          }
          function clearResult() { jobResult.hidden = true; jobResult.textContent = ''; }
          function paintJob(job) {
            jobMessage.textContent = `${states.get(job.state)} · ${job.request_id}`;
            clearResult();
            if (job.state === 'succeeded') {
              jobResult.textContent = JSON.stringify(job.result,null,2); jobResult.hidden = false;
            }
          }
          async function lookup(requestId) {
            if (!live()) return;
            reading?.abort();
            const lookup = reading = new win.AbortController();
            const request = win.AbortSignal.any([scope,lookup.signal]);
            selected = requestId;
            for (const row of list.querySelectorAll('button')) {
              if (row.dataset.requestId === selected) row.setAttribute('aria-current','true');
              else row.removeAttribute('aria-current');
            }
            clearResult(); jobMessage.textContent = '正在读取任务…';
            try {
              const job = await send(request,'GET',path + '/jobs/' + requestId);
              if (live() && reading === lookup) {
                if (!jobOk(job,requestId)) throw Error('Invalid job');
                paintJob(job);
              }
            } catch (error) {
              if (live() && reading === lookup) jobMessage.textContent = errorText(error);
            }
          }
          async function refreshJobs() {
            if (!live() || refreshing || submitting) return;
            refreshing = true; syncSubmit();
            listMessage.textContent = '正在读取任务列表…';
            try {
              const response = await send(scope,'GET',path + '/jobs');
              if (!live()) return;
              if (!Array.isArray(response?.items)) throw Error('Invalid jobs');
              jobs = response.items.filter(summaryOk);
              listMessage.textContent = ''; paintJobs();
              if (selected) void lookup(selected);
            } catch (error) {
              if (live()) listMessage.textContent = errorText(error);
            } finally {
              if (live()) { refreshing = false; syncSubmit(); }
            }
          }
          const uncertain = '未确认任务是否已提交。可以刷新任务，或使用同一编号和相同内容重试。';
          function syncSubmit() {
            const unconfirmed = pending.has(id);
            form.group.disabled = submitting || refreshing || unconfirmed;
            retry.hidden = !unconfirmed; retry.disabled = submitting || refreshing;
            refresh.disabled = submitting || refreshing;
          }
          async function submit(entry) {
            if (!live() || submitting || refreshing || !entry) return;
            const {requestId,body} = entry;
            const before = reading;
            pending.set(id,entry); submitting = true; syncSubmit();
            submission.textContent = '正在提交任务…';
            try {
              const job = await send(scope,'POST',path + '/jobs',body);
              if (!live()) return;
              if (!jobOk(job,requestId)) throw Error('Invalid job receipt');
              pending.delete(id);
              jobs = [job,...jobs.filter(previous => previous.request_id !== requestId)].slice(0,100);
              if (reading === before) { reading?.abort(); reading = null; selected = requestId; paintJob(job); }
              paintJobs();
              submission.textContent = `已收到任务回执 · ${requestId}`;
              form.form.reset();
            } catch (error) {
              if (!live()) return;
              if (!error?.status || error.status === 408 || error.status >= 500) {
                submission.textContent = `${uncertain} · ${requestId}`;
              } else {
                pending.delete(id); submission.textContent = errorText(error);
              }
            } finally {
              if (live()) { submitting = false; syncSubmit(); }
            }
          }
          form.form.addEventListener('submit', event => {
            event.preventDefault();
            if (!live() || submitting || refreshing || pending.has(id)) return;
            const payload = form.collect(submission);
            if (payload === null) return;
            if (typeof win.crypto?.randomUUID !== 'function') {
              submission.textContent = '需要安全连接才能生成任务编号。'; return;
            }
            const requestId = win.crypto.randomUUID();
            void submit({requestId,body:`{"request_id":${JSON.stringify(requestId)},"payload":${payload}}`});
          });
          paintJobs(); syncSubmit();
          if (pending.has(id)) submission.textContent = `${uncertain} · ${pending.get(id).requestId}`;
        }
      }
      void list();
    }
    function hide() {
      if (page === null) return;
      page.close(); page = null;
      wipe(content);
    }
    function reset() { hide(); pending.clear(); }
    return {show,hide,reset};
  }
  return {allows,transport,mount};
});
