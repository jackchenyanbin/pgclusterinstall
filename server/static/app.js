/* 组件部署平台前端逻辑：向导(schema 驱动) / 进度(WS) / 状态 / 卸载 / 历史 / 离线包 */
const { createApp, ref, reactive, computed, watch, nextTick, onMounted, onUnmounted } = Vue;

// 进度/历史/状态共用的状态文案（进度页签组件与主模板共享）
const statusText = (s) => ({ running: "执行中", success: "成功", failed: "失败", cancelled: "已取消" }[s] || s);
const hostStatusText = (s) => ({ pending: "等待", running: "执行中", ok: "完成", failed: "失败" }[s] || s);
const kindText = (k) => ({ deploy: "部署", teardown: "卸载", bundle: "离线包", tune: "系统调优" }[k] || k);
// 预计耗时/完成时刻展示共用工具（进度页签）
const parseTs = (s) => { const t = new Date(String(s || "").replace(" ", "T")).getTime(); return isNaN(t) ? 0 : t; };
const fmtDur = (ms) => {
  const m = Math.round(ms / 60000);
  if (m < 1) return "不足 1 分钟";
  if (m < 60) return `${m} 分钟`;
  return `${Math.floor(m / 60)} 小时 ${m % 60} 分钟`;
};
const hmOf = (t) => { const d = new Date(t); return String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0"); };
const nowStr = () => { const d = new Date(); const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`; };
// 进度页签组件实例注册表：页签适配层刷新的入口（taskId → {refresh}）
const PROGRESS_VIEWS = {};

async function api(path, method = "GET", body = null) {
  const opt = { method, headers: { "Content-Type": "application/json" } };
  if (body) opt.body = JSON.stringify(body);
  const r = await fetch("/deploy" + path, opt);
  if (r.status === 401) { location.href = "/login?next=/deploy/"; throw new Error("未登录"); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || `请求失败 (${r.status})`);
  return data;
}

const app = createApp({
  setup() {
    // 多页签：模型由共享内核 tabs-core.js 提供（适配层 tabs.js），
    // 这里只保留响应式渲染态：已开列表 + 激活键（v-show 保活，切页签不丢状态）
    const openedKeys = ref(["wizard"]);
    const activeKey = ref("wizard");
    const baseView = computed(() => activeKey.value.split(":")[0]);
    const progressKeys = computed(() => openedKeys.value.filter(k => k.indexOf("progress:") === 0));
    function openView(key) {
      if (window.DEPLOY_TABS) window.DEPLOY_TABS.open(key);
      else {   // 内核缺失降级：经典单页切换
        if (!openedKeys.value.includes(key)) openedKeys.value.push(key);
        activeKey.value = key;
      }
    }
    const openTask = (id) => openView("progress:" + id);
    function onTaskDone(kind) { refreshRunning(); if (kind === "bundle") loadBundles(); }
    function renameTab(key, title) { if (window.DEPLOY_TABS) window.DEPLOY_TABS.rename(key, title); }
    const meta = reactive({ version: "3.3.1", stage_weights: {}, components: [] });
    const runningId = ref(null);
    const submitting = ref(false);
    const pages = [
      { key: "wizard", name: "部署向导", icon: "&#9670;" },
      { key: "progress", name: "任务进度", icon: "&#9654;" },
      { key: "status", name: "集群状态", icon: "&#9673;" },
      { key: "teardown", name: "卸载清理", icon: "&#9003;" },
      { key: "history", name: "历史任务", icon: "&#8801;" },
      { key: "bundle", name: "离线包制作", icon: "&#11015;" },
      { key: "tune", name: "系统调优", icon: "&#9881;" },
    ];

    // ---------------- 向导（组件/模式/表单均由 meta.components 驱动） ----------------
    const newHost = () => ({ ip: "", ssh_port: 22, ssh_user: "root", ssh_pass: "", node_name: "" });
    const wizard = reactive({
      step: 1, component: "pg", mode: "single", offline: false, error: "",
      hosts: [newHost()], params: { _miss: {} },
    });
    const curSpec = computed(() => meta.components.find(c => c.key === wizard.component) || null);
    const curMode = computed(() => (curSpec.value && curSpec.value.modes[wizard.mode]) || null);
    const modeCards = computed(() => {
      const spec = curSpec.value;
      if (!spec) return [];
      return Object.entries(spec.modes).map(([k, m]) => ({
        key: k, name: m.label, desc: m.desc,
        n: m.hosts.min === m.hosts.max ? `${m.hosts.min} 台机器` : `≥ ${m.hosts.min} 台机器`,
      }));
    });
    const compName = (key) => {
      const c = meta.components.find(x => x.key === key);
      return c ? c.name : ({ systune: "系统调优" }[key] || key || "pg");
    };
    const modeHint = computed(() => (curMode.value && curMode.value.hint) || "");
    // 预计耗时：基准分钟（在线、最小机器数）按机器数放大、离线打折；
    // 与后端 registry.estimate_minutes 同一公式，确认步展示预计完成时刻
    const etaMinutes = computed(() => {
      const m = curMode.value;
      if (!m || !m.eta_minutes) return 0;
      const n = Math.max(m.hosts.min, wizard.hosts.length);
      let est = m.eta_minutes * (0.4 + 0.6 * n / m.hosts.min);
      if (wizard.offline) est *= 0.6;
      return Math.max(1, Math.round(est));
    });
    const etaText = computed(() => {
      if (!etaMinutes.value) return "暂无估算";
      const d = new Date(Date.now() + etaMinutes.value * 60000);
      const hm = String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
      return `约 ${etaMinutes.value} 分钟 · 预计 ${hm} 完成`;
    });
    const hostRole = (i) => {
      const role = curMode.value && curMode.value.role;
      if (role === "master_slave") return i === 0 ? "主库" : `从库${i}`;
      if (role === "node") return `节点${i + 1}`;
      return wizard.hosts.length > 1 ? `单机${i + 1}` : "单机";
    };
    const modeName = (m, key) => {
      const spec = meta.components.find(c => c.key === (key || wizard.component));
      if (spec && spec.modes[m]) return spec.modes[m].label;
      return { single: "单机", master_slave: "主从", ha: "HA 高可用", cluster: "集群",
               distributed: "分布式集群", bundle: "离线包", teardown: "卸载",
               tune: "场景调优", rollback: "备份回滚" }[m] || m;
    };
    const canAddHost = computed(() => curMode.value && wizard.hosts.length < curMode.value.hosts.max);
    const addLabel = computed(() => (curMode.value && curMode.value.add_label) || "+ 添加机器");
    const canRemove = (i) => {
      const m = curMode.value;
      if (!m || m.hosts.max <= m.hosts.min || wizard.hosts.length <= m.hosts.min) return false;
      return m.role === "master_slave" ? i > 0 : true;   // 主从模式保留主库行
    };

    function resetParams() {
      const spec = curSpec.value, p = { _miss: {} };
      if (spec) spec.form.forEach(f => {
        p[f.key] = f.default !== undefined ? f.default : (f.type === "number" ? null : "");
      });
      wizard.params = p;
    }
    watch(() => wizard.component, () => {
      const spec = curSpec.value;
      if (!spec) return;
      wizard.mode = Object.keys(spec.modes)[0];
      resetParams();
      wizard.hosts.length = 0;
      wizard.hosts.push(newHost());
      conf.files = []; conf.defaults = {}; conf.tab = 0; conf.stale = false;
      wizard.error = ""; wizard.step = 1;
    });
    watch(() => wizard.mode, () => {
      const m = curMode.value;
      if (!m) return;
      const n = m.hosts.min === m.hosts.max ? m.hosts.min
        : Math.min(m.hosts.max, Math.max(m.hosts.min, wizard.hosts.length));
      while (wizard.hosts.length < n) wizard.hosts.push(newHost());
      wizard.hosts.length = n;
      // 尾部空行收敛到新模式最小机器数（已填数据的行保留）
      const isEmpty = h => !h.ip && !h.ssh_pass && !h.node_name;
      while (wizard.hosts.length > m.hosts.min && isEmpty(wizard.hosts[wizard.hosts.length - 1])) wizard.hosts.pop();
      // 模式切换：清除上一模式的校验错误与红框标记
      wizard.error = "";
      wizard.hosts.forEach(h => { h._miss = null; });
      conf.files = []; conf.defaults = {}; conf.tab = 0; conf.stale = false;
    });
    const addHost = () => wizard.hosts.push(newHost());

    // 当前模式下可见的表单字段（show_if / show_if_param / online_only / offline_only 过滤）
    const visibleFields = computed(() => {
      const spec = curSpec.value;
      if (!spec) return [];
      return spec.form.filter(f =>
        (!f.show_if || f.show_if.includes(wizard.mode)) &&
        (!f.show_if_param || Object.entries(f.show_if_param).every(([k, vals]) => {
          let v = wizard.params[k];
          if (v === undefined || v === null || v === "") {
            const df = spec.form.find(x => x.key === k);
            v = df ? df.default : "";
          }
          return vals.includes(String(v));
        })) &&
        (wizard.offline ? !f.online_only : !f.offline_only));
    });
    const paramFields = computed(() => visibleFields.value.filter(f => !f.online_only && !f.offline_only));
    const packageFields = computed(() => visibleFields.value.filter(f => f.online_only));
    const packageField = computed(() => packageFields.value[0] || null);
    const offlineField = computed(() => visibleFields.value.find(f => f.offline_only) || null);
    const summaryFields = computed(() => visibleFields.value.filter(f => f.summary));
    const clearMiss = (key) => { wizard.params._miss && (wizard.params._miss[key] = false); };

    function testConn(h) {
      if (!h.ip) return Promise.resolve();
      if (h._testPromise) return h._testPromise;   // 复用进行中的测试，避免并发重复握手
      h._testing = true; h._test = null;
      h._testPromise = api("/api/test-connection", "POST",
        { ip: h.ip, ssh_user: h.ssh_user, ssh_pass: h.ssh_pass, ssh_port: h.ssh_port })
        .then(r => { h._test = { ok: r.ok, msg: r.ok ? "✓ " + r.message : "✗ " + r.message }; })
        .catch(e => { h._test = { ok: false, msg: "✗ " + e.message }; })
        .finally(() => { h._testing = false; h._testPromise = null; });
      return h._testPromise;
    }
    // 凭据/地址变更后清除该行旧测试结论，避免旧 ✓ 误导（与 dbTestResult 同语义）
    watch(() => wizard.hosts.map(h => [h.ip, h.ssh_port, h.ssh_user, h.ssh_pass].join("|")),
      (nv, ov) => {
        wizard.hosts.forEach((h, i) => { if (!ov || nv[i] !== ov[i]) h._test = null; });
      });

    // 全部目标机并行连通性预检：总耗时≈最慢一台；逐行结果复用 testConn 的 _test 徽标
    const connChecking = ref(false);
    async function checkHostsConn() {
      connChecking.value = true;
      await Promise.all(wizard.hosts.map(h => testConn(h)));
      connChecking.value = false;
      const errs = [];
      wizard.hosts.forEach((h, i) => {
        if (!h._test || !h._test.ok)
          errs.push(`${hostRole(i)} ${h.ip}：${(h._test && h._test.msg) || "未测试"}`);
      });
      return errs.join("；");
    }

    // 外接数据库连接测试（表单字段声明 test_db 时显示按钮）
    const dbTesting = ref(false);
    const dbTestResult = ref(null);
    async function testDbConn() {
      dbTesting.value = true; dbTestResult.value = null;
      const p = wizard.params;
      try {
        const r = await api("/api/test-db", "POST", {
          component: wizard.component, db_type: p.db_type, db_host: p.db_host,
          db_port: p.db_port, db_user: p.db_user, db_pass: p.db_pass,
          db_ssh_user: p.db_ssh_user, db_ssh_pass: p.db_ssh_pass, db_cli: p.db_cli,
        });
        dbTestResult.value = { ok: r.ok, msg: (r.ok ? "✓ " : "✗ ") + r.message };
      } catch (e) { dbTestResult.value = { ok: false, msg: "✗ " + e.message }; }
      dbTesting.value = false;
    }
    // 组件/模式/数据源或连接目标变化时，清除上一次的测试结果，避免旧结论误导
    watch(() => [wizard.component, wizard.mode, wizard.params.db_type,
                 wizard.params.db_host, wizard.params.db_port],
      () => { dbTestResult.value = null; });

    function validHosts(hosts, roleFn) {
      // 逐台逐字段检查：返回具体错误文案，并在对应行标记 _miss 供输入框红框高亮
      const errs = [];
      hosts.forEach((h, i) => {
        const role = roleFn ? roleFn(i) : `机器${i + 1}`;
        const label = h.ip ? `${role} ${h.ip}` : `${role}（第 ${i + 1} 行）`;
        const miss = {};
        if (!h.ip) { miss.ip = true; errs.push(`${label} 未填写 IP`); }
        if (!h.ssh_user) { miss.ssh_user = true; errs.push(`${label} 未填写用户名`); }
        if (!h.ssh_pass) { miss.ssh_pass = true; errs.push(`${label} 未填写密码`); }
        h._miss = Object.keys(miss).length ? miss : null;
      });
      return errs.join("；");
    }
    function validateParams() {
      // 按 schema 校验必填/长度，直接指出缺哪个，不等提交时才报服务端错误
      const p = wizard.params, errs = [];
      p._miss = {};
      visibleFields.value.forEach(f => {
        if (!f.required) return;
        const v = p[f.key];
        if (v === undefined || v === null || String(v).trim() === "") {
          p._miss[f.key] = true; errs.push(`${f.short || f.label}未填写`);
        } else if (f.min_len && String(v).length < f.min_len) {
          p._miss[f.key] = true; errs.push(`${f.short || f.label}长度不能少于 ${f.min_len} 位`);
        }
      });
      // 台账记录仍在但文件已被误删：参数步即拦，不等提交才报服务端 400
      if (offlineMissing.value) errs.push("离线包文件已缺失（台账记录仍在），请重新选择或重新制作");
      return errs.join("；");
    }
    async function gotoStep(n) {
      // 步骤栏点击跳转：回退自由；前进逐级校验，不满足则落在对应步骤并红框提示
      if (n === wizard.step || connChecking.value) return;
      wizard.error = "";
      // 进入参数步刷新向导下拉源：与台账表分页解耦
      if (n === 3) loadWizardBundles();
      if (n > wizard.step) {
        if (n >= 3) {
          const err = validHosts(wizard.hosts, hostRole);
          if (err) { wizard.error = err; wizard.step = 2; return; }
          // 离开机器步前并行预检连通性：不通的行留在本步逐行 ✗ 提示
          if (wizard.step === 2) {
            const cerr = await checkHostsConn();
            if (cerr) { wizard.error = cerr; wizard.step = 2; return; }
          }
          if (!conf.files.length) loadConfPreview();
        }
        if (n >= 4) {
          // 前进前重拉台账复核 exists：页面停留期间文件被误删也能即时拦住
          await loadWizardBundles();
          // 完整性复核：重算哈希比对台账封存，被替换的包拦在参数步；
          // 已缺失的文件跳过（validateParams 给「缺失」文案，避免两套报错混淆）
          const of = offlineField.value;
          const curPath = of ? wizard.params[of.key] : "";
          const ledRow = wizardBundles.value.find(b => b.path === curPath);
          if (wizard.offline && of && curPath && (!ledRow || ledRow.exists !== false)) {
            try {
              const v = await api("/api/bundles/verify", "POST", { path: curPath });
              if (!v.ok) { wizard.error = v.reason; wizard.step = 3; return; }
            } catch (e) { wizard.error = e.message; wizard.step = 3; return; }
          }
          const err = validateParams();
          if (err) { wizard.error = err; wizard.step = 3; return; }
        }
      }
      wizard.step = n;
    }
    const cleanHosts = (hosts) => hosts.map(h => ({
      ip: h.ip, ssh_port: h.ssh_port || 22, ssh_user: h.ssh_user,
      ssh_pass: h.ssh_pass, node_name: h.node_name || "",
    }));

    async function submitDeploy() {
      wizard.error = "";
      submitting.value = true;
      // 提交前复核连通性：参数/确认步停留期间机器或凭据可能已变化，
      // 不通则落回机器步逐行提示，不产生必失败的任务记录
      const cerr = await checkHostsConn();
      if (cerr) {
        wizard.error = cerr; wizard.step = 2; submitting.value = false; return;
      }
      const params = { ...wizard.params, hosts: cleanHosts(wizard.hosts) };
      delete params._miss;
      const offKey = offlineField.value && offlineField.value.key;
      if (!wizard.offline && offKey) params[offKey] = "";
      const ov = {};
      conf.files.forEach(f => { if (isConfEdited(f)) ov[f.key] = f.content; });
      if (Object.keys(ov).length) params.conf_overrides = ov;
      try {
        const r = await api("/api/deploy", "POST",
          { component: wizard.component, mode: wizard.mode, params });
        await openTask(r.task_id);
      } catch (e) { wizard.error = e.message; }
      submitting.value = false;
    }

    // ---------------- 配置预览 / 编辑 ----------------
    const conf = reactive({ files: [], defaults: {}, tab: 0, loading: false, error: "", stale: false });
    async function loadConfPreview() {
      const curKey = conf.files[conf.tab] && conf.files[conf.tab].key;
      conf.loading = true; conf.error = ""; conf.stale = false;
      try {
        const params = { ...wizard.params, hosts: cleanHosts(wizard.hosts) };
        delete params._miss;
        const r = await api("/api/config-preview", "POST",
          { component: wizard.component, mode: wizard.mode, params });
        conf.files = r.files;
        conf.defaults = {};
        r.files.forEach(f => conf.defaults[f.key] = f.content);
        // 刷新后保持当前选中的 Tab（模式切换后文件变化则回到第一个）
        const idx = r.files.findIndex(f => f.key === curKey);
        conf.tab = idx >= 0 ? idx : 0;
      } catch (e) { conf.error = e.message; }
      conf.loading = false;
    }
    const isConfEdited = (f) => !f.readonly && f.content.trim() !== (conf.defaults[f.key] || "").trim();
    const confEditedCount = computed(() => conf.files.filter(isConfEdited).length);
    function restoreConf(f) { f.content = conf.defaults[f.key]; }
    function refreshConf() {
      if (confEditedCount.value && !confirm("刷新预览将丢弃已编辑的内容，确认继续？")) return;
      loadConfPreview();
    }
    // schema 声明 watch 的字段/IP 变化会影响默认配置：未编辑则静默重新生成，已编辑则提示刷新
    watch(() => {
      const spec = curSpec.value;
      const keys = spec ? spec.form.filter(f => f.watch).map(f => f.key) : [];
      return [...keys.map(k => wizard.params[k]), wizard.hosts.map(h => h.ip).join(",")];
    }, () => {
      if (wizard.step !== 3 || !conf.files.length) return;
      if (confEditedCount.value) conf.stale = true;
      else loadConfPreview();
    });

    // ---------------- 历史 / 状态 / 卸载（列表均分页，每页条数可调） ----------------
    const histSize = ref(20), depSize = ref(20), bundleSize = ref(20);
    const history = ref([]);
    const histPage = ref(1);
    const histTotal = ref(0);
    async function loadHistory(p = histPage.value) {
      p = Number(p);   // 防事件对象等非法页码（如无参 @click 传入 MouseEvent）触发 422
      if (!Number.isInteger(p) || p < 1) p = 1;
      try {
        const r = await api(`/api/tasks?page=${p}&page_size=${histSize.value}`);
        history.value = r.tasks; histPage.value = r.page; histTotal.value = r.total;
        runningId.value = r.running;
      } catch (e) { /* ignore */ }
    }
    async function refreshRunning() {
      try { const r = await api("/api/tasks?page=1&page_size=1"); runningId.value = r.running; } catch (e) { /* ignore */ }
    }
    // 状态/卸载页的部署任务下拉：独立分页查询（kind 过滤）
    const deployTasks = ref([]);
    const depPage = ref(1);
    const depTotal = ref(0);
    async function loadDeployTasks(p = depPage.value) {
      p = Number(p);
      if (!Number.isInteger(p) || p < 1) p = 1;
      try {
        const r = await api(`/api/tasks?kind=deploy&page=${p}&page_size=${depSize.value}`);
        deployTasks.value = r.tasks; depPage.value = r.page; depTotal.value = r.total;
      } catch (e) { /* ignore */ }
    }

    const statusTaskId = ref("");
    const statusTitle = ref("");
    const statusData = ref(null);
    const statusLoading = ref(false);
    const statusError = ref("");
    const isPgStatus = computed(() => statusData.value &&
      (!statusData.value.component || statusData.value.component === "pg"));
    async function loadStatus() {
      statusLoading.value = true; statusData.value = null; statusError.value = "";
      try { statusData.value = await api("/api/status", "POST", { task_id: statusTaskId.value }); }
      catch (e) {
        // 404 多为旧列表/旧页签残留 id（服务重启或数据目录切换）：刷新列表并结果区内联提示
        if (/任务不存在/.test(e.message)) {
          loadDeployTasks(1); loadHistory(1);
          statusError.value = "任务不存在：任务列表已刷新（旧列表中的任务可能来自重启前的服务或不同数据目录），请重新选择任务后查询";
        } else statusError.value = e.message;
      }
      statusLoading.value = false;
    }
    function quickStatus(id, title) {
      statusTaskId.value = id; statusTitle.value = title || "";
      openView("status"); loadStatus();
      // 结果区在任务表格下方（首屏外），自动滚动过去避免点击后看似无反应
      nextTick(() => {
        const el = document.getElementById("status-result");
        el && el.scrollIntoView({ behavior: "smooth", block: "start" });
      });
    }
    // 刷新反馈：列表数据未变化时点击刷新也有可见回应（已刷新 HH:MM:SS）；
    // 集群状态刷新同时重查已选任务的状态结果，卸载/历史保持当前页码
    const refreshMark = reactive({ history: "", status: "", teardown: "" });
    const markRefresh = (k) => { refreshMark[k] = new Date().toTimeString().slice(0, 8); };
    async function refreshHistory() { await loadHistory(histPage.value); markRefresh("history"); }
    async function refreshStatus() {
      await loadDeployTasks(depPage.value);
      if (statusTaskId.value) await loadStatus();
      markRefresh("status");
    }
    async function refreshTeardown() { await loadDeployTasks(depPage.value); markRefresh("teardown"); }

    const tdComponent = ref("pg");
    const tdHosts = ref([newHost()]);
    async function teardownManual() {
      const err = validHosts(tdHosts.value);
      if (err) { alert(err); return; }
      if (!confirm(`确认卸载填写机器上的 ${compName(tdComponent.value)}？数据目录将被删除！`)) return;
      try {
        const r = await api("/api/teardown", "POST",
          { hosts: cleanHosts(tdHosts.value), component: tdComponent.value });
        openTask(r.task_id);
      } catch (e) { alert(e.message); }
    }
    async function quickTeardown(id) {
      if (!confirm("确认卸载该任务涉及的全部机器？数据目录将被删除！")) return;
      try { const r = await api("/api/teardown", "POST", { task_id: id }); openTask(r.task_id); }
      catch (e) { alert(taskGoneMsg(e)); }
    }
    async function redeploy(id) {
      if (!confirm("使用原参数重新发起部署？")) return;
      try { const r = await api(`/api/tasks/${id}/redeploy`, "POST"); openTask(r.task_id); }
      catch (e) { alert(taskGoneMsg(e)); }
    }
    // 任务 id 失效（旧列表/旧页签残留）：刷新列表并给出可理解的提示，而非裸 404 文案
    function taskGoneMsg(e) {
      if (/任务不存在/.test(e.message)) {
        loadDeployTasks(1); loadHistory(1);
        return "任务不存在：任务列表已刷新（该任务可能来自重启前的服务或不同数据目录），请重新选择";
      }
      return e.message;
    }

    // ---------------- 离线包（组件下拉 + schema 驱动表单） ----------------
    const bundles = ref([]);
    const bundlePage = ref(1);
    const bundleTotal = ref(0);
    const bundleError = ref("");
    const bundleComponent = ref("pg");
    const bundleForm = reactive({});
    const bundleHelper = reactive({ ip: "", ssh_port: 22, ssh_user: "root", ssh_pass: "" });
    const bundleSpecs = computed(() => meta.components.filter(c => c.has_bundle));
    const bundleFields = computed(() => {
      const c = meta.components.find(x => x.key === bundleComponent.value);
      return (c && c.bundle_form) || [];
    });
    function resetBundleForm() {
      Object.keys(bundleForm).forEach(k => delete bundleForm[k]);
      bundleFields.value.forEach(f => {
        bundleForm[f.key] = f.default !== undefined ? f.default : "";
      });
    }
    watch(bundleComponent, () => { resetBundleForm(); bundleError.value = ""; });
    async function loadBundles(p = bundlePage.value) {
      try {
        const r = await api(`/api/bundles?page=${p}&page_size=${bundleSize.value}`);
        bundles.value = r.bundles; bundlePage.value = r.page; bundleTotal.value = r.total;
      } catch (e) { /* ignore */ }
    }
    async function submitBundle() {
      bundleError.value = "";
      if (!bundleHelper.ip || !bundleHelper.ssh_pass) {
        bundleError.value = "请填写辅助机 IP 与密码"; return;
      }
      submitting.value = true;
      try {
        const r = await api("/api/bundle", "POST",
          { component: bundleComponent.value, params: { ...bundleForm, helper: { ...bundleHelper } } });
        await openTask(r.task_id);
      } catch (e) { bundleError.value = e.message; }
      submitting.value = false;
    }

    // 默认保存路径：新包落点可配置；台账存绝对路径，切换后历史记录仍可查
    const bundleDir = reactive({ path: "", default: "", is_default: true,
                                 edit: "", saving: false, error: "", msg: "" });
    async function loadBundleDir() {
      try {
        const r = await api("/api/bundle-dir");
        Object.assign(bundleDir, { path: r.path, default: r.default,
                                   is_default: r.is_default, edit: r.path });
      } catch (e) { /* ignore */ }
    }
    async function saveBundleDir(reset) {
      bundleDir.saving = true; bundleDir.error = ""; bundleDir.msg = "";
      try {
        const r = await api("/api/bundle-dir", "POST", { path: reset ? "" : bundleDir.edit });
        Object.assign(bundleDir, { path: r.path, default: r.default,
                                   is_default: r.is_default, edit: r.path });
        bundleDir.msg = reset ? "已恢复默认路径"
          : "默认保存路径已更新，新制作的离线包将保存到该目录";
        loadBundles(1);
      } catch (e) { bundleDir.error = e.message; }
      bundleDir.saving = false;
    }
    // 向导下拉独立数据源：component 过滤 + 首页全量（服务端上限 100），
    // 不与「离线包制作」页台账表共用 bundles/bundlePage，避免翻页状态被重置或下拉被当页截断
    const wizardBundles = ref([]);
    async function loadWizardBundles() {
      try {
        const r = await api(`/api/bundles?page=1&page_size=100&component=${wizard.component}`);
        wizardBundles.value = r.bundles;
      } catch (e) { /* ignore */ }
    }
    // 只列当前组件且文件存在的包，防跨组件误选（兼防切换组件后旧响应闪显）；
    // 归属不明的历史包（component 空）不进任何组件下拉，仍可用「选择文件」挑中
    const pickBundles = computed(() => wizardBundles.value.filter(
      b => b.component === wizard.component && b.exists !== false && b.record_ok !== false));
    // 下拉回显：当前路径命中台账包则选中该项；手填/文件选择的路径停在占位项
    const bundlePickValue = computed(() => {
      const f = offlineField.value;
      const cur = f ? wizard.params[f.key] : "";
      return pickBundles.value.some(b => b.path === cur) ? cur : "";
    });
    async function pickBundle(path) {
      const f = offlineField.value;
      if (!f || !path) return;
      // 选中即校验：重算哈希比对台账加密封存，被替换/修改的包拒绝写入
      try {
        const v = await api("/api/bundles/verify", "POST", { path });
        if (!v.ok) { wizard.error = v.reason; return; }
      } catch (e) { wizard.error = e.message; return; }
      wizard.params[f.key] = path;
      clearMiss(f.key);
    }
    // 缺失早期警告：当前路径命中台账但文件已删（exists=false）；
    // 非台账的手填路径客户端无法 stat，仍由提交时服务端校验兜底
    const offlineMissing = computed(() => {
      const f = offlineField.value;
      const cur = f ? wizard.params[f.key] : "";
      return !!cur && wizardBundles.value.some(b => b.path === cur && b.exists === false);
    });

    // ---------------- 文件选择器（控制端本地目录浏览） ----------------
    const picker = reactive({
      show: false, path: "", parent: null, entries: [], loading: false, error: "",
      obj: null, key: "", page: 1, total: 0, size: 50,
    });
    async function loadFs(path, p = 1) {
      picker.loading = true; picker.error = "";
      try {
        const r = await api(`/api/fs?path=${encodeURIComponent(path || "")}&page=${p}&page_size=${picker.size}`);
        picker.path = r.path; picker.parent = r.parent; picker.entries = r.entries;
        picker.page = r.page; picker.total = r.total;
      } catch (e) { picker.error = e.message; }
      picker.loading = false;
    }
    function openPicker(obj, key) {
      picker.obj = obj; picker.key = key; picker.show = true;
      const cur = obj[key];
      // 已填路径则从其所在目录开始，否则从上次浏览位置/盘符列表开始
      loadFs(cur ? cur.replace(/[\\/][^\\/]+$/, "") : picker.path);
    }
    function pickFile(path) {
      picker.obj[picker.key] = path;
      // 程序化赋值不触发 input 的 @input：必填红框在此补消（仅 wizard.params 等带 _miss 的对象生效）
      if (picker.obj._miss) picker.obj._miss[picker.key] = false;
      picker.show = false;
    }

    // ---------------- 安装包上传（浏览器本地文件 → 控制端 data/packages/） ----------------
    const uploading = ref(false);
    const uploadInput = ref(null);
    let uploadKey = "";
    function chooseUpload(key) {
      uploadKey = key;
      if (uploadInput.value) uploadInput.value.click();
    }
    async function onUploadFile(ev) {
      const file = ev.target.files[0];
      ev.target.value = "";   // 允许重复选同一文件
      if (!file || !uploadKey) return;
      uploading.value = true; wizard.error = "";
      try {
        // 原始文件流上传（免 multipart），文件名走 query
        const r = await fetch("/deploy/api/upload-package?name=" + encodeURIComponent(file.name),
          { method: "POST", body: file });
        if (r.status === 401) { location.href = "/login?next=/deploy/"; throw new Error("未登录"); }
        const data = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(data.detail || `上传失败 (${r.status})`);
        wizard.params[uploadKey] = data.path;
        clearMiss(uploadKey);
      } catch (e) { wizard.error = "安装包上传失败：" + e.message; }
      uploading.value = false;
    }

    // ---------------- 系统调优（sysctl-tune.sh 场景化内核调优） ----------------
    const tune = reactive({
      hosts: [newHost()], scenario: "general", scenarios: [], recommend: {}, notes: {},
      backupRoot: "/var/backups/sysctl-tune",
      opts: { no_apply: false, no_limits_d: false, thp: "", persist_thp: false,
              tfo: "", no_bbr: false, with_tmpfs: false, slim_services: false, io_cpu: false },
      error: "", dryRunning: false, dryResults: [],
      taskId: "", status: "", logs: [], results: [],
      confirmShow: false, submitting: false,
      backupHost: "", backups: [], backupsLoading: false, backupsLoaded: false, backupsError: "",
      // 可编辑参数清单：rules/paramRisk/groups 由 scenarios 下发；基线推荐仅由无覆盖 dry-run 写入
      rules: {}, paramRisk: {}, baseRecommend: {}, baseNofile: 0,
      groups: [], groupCollapsed: {}, groupFilter: "",
      overrides: {}, deletes: [], customs: [],
      newKey: "", newValue: "", editError: "",
      ovErrors: [], ovWarnings: [], ovRisk: [], confirmedRisk: false,
    });
    const tuneAutoScroll = ref(true);
    const tuneLogBox = ref(null);
    let tuneWs = null, tuneWsRetry = null, tuneLastSeq = 0;

    async function loadTuneScenarios() {
      if (tune.scenarios.length) return;
      try {
        const r = await api("/api/systune/scenarios");
        tune.scenarios = r.scenarios; tune.recommend = r.recommend || {};
        tune.notes = r.param_notes || {};
        tune.rules = r.param_rules || {}; tune.paramRisk = r.param_risk || {};
        tune.groups = r.param_groups || [];
        tune.backupRoot = r.backup_root || tune.backupRoot;
      } catch (e) { /* ignore */ }
    }
    const tuneScenarioDescOf = (k) => { const s = tune.scenarios.find(x => x.key === k); return s ? s.desc : ""; };
    const tuneScenarioDesc = computed(() => tuneScenarioDescOf(tune.scenario));
    const TUNE_OPT_LABELS = {
      no_apply: "仅写文件不生效（--no-apply）", no_limits_d: "不写 limits.d（--no-limits-d）",
      persist_thp: "THP 持久化（--persist-thp）", no_bbr: "强制关闭 BBR（--no-bbr）",
      with_tmpfs: "tmpfs 挂载（--with-tmpfs）", slim_services: "服务瘦身（--slim-services）",
      io_cpu: "I/O 与 CPU 调优（--io-cpu）",
    };
    const TUNE_HIGH_RISK = [
      { key: "with_tmpfs", label: "tmpfs 挂载（--with-tmpfs）",
        impact: "/tmp、/var/tmp 挂为内存文件系统（size=1g），重启数据丢失，确认无落盘依赖（core dump / 本地缓存 / 临时文件）" },
      { key: "slim_services", label: "服务瘦身（--slim-services）",
        impact: "stop+disable 桌面/外设/邮件类服务（postfix 关闭后系统邮件通知不可用，tuned 关闭后动态调优 profile 失效），原状态记入备份可回滚" },
      { key: "io_cpu", label: "I/O 与 CPU 调优（--io-cpu）",
        impact: "I/O 调度器与 CPU 调频 performance，仅运行时生效，重启失效" },
    ];
    const tuneHighRisk = computed(() => TUNE_HIGH_RISK.filter(x => tune.opts[x.key]));
    const tuneOptsText = computed(() => {
      const parts = Object.entries(TUNE_OPT_LABELS).filter(([k]) => tune.opts[k]).map(([, v]) => v);
      if (tune.opts.thp) parts.push(`THP 强制 ${tune.opts.thp}（--thp）`);
      if (tune.opts.tfo) parts.push(tune.opts.tfo === "on" ? "强制开启 TFO（--tfo）" : "强制关闭 TFO（--no-tfo）");
      return parts.join("；");
    });
    // ---------------- 可编辑参数清单（覆盖仅作用于本次任务下发，不改脚本场景默认） ----------------
    function resetTuneEdits(clearBase) {
      tune.overrides = {}; tune.deletes = []; tune.customs = [];
      tune.ovErrors = []; tune.ovWarnings = []; tune.ovRisk = []; tune.editError = "";
      tune.confirmedRisk = false;
      if (clearBase) { tune.baseRecommend = {}; tune.baseNofile = 0; }
    }
    watch(() => tune.scenario, () => resetTuneEdits(true));   // 换场景基线失效，编辑全部作废
    const tuneEditRows = computed(() => {
      const rows = Object.keys(tune.baseRecommend).map(k => ({
        key: k, custom: false, ref: null, recommend: tune.baseRecommend[k],
        deleted: tune.deletes.includes(k),
        modified: tune.overrides[k] !== undefined &&
          String(tune.overrides[k]).replace(/\s+/g, " ").trim() !== tune.baseRecommend[k],
      }));
      tune.customs.forEach(c => rows.push({ key: c.key, custom: true, ref: c, recommend: "", deleted: false, modified: true }));
      return rows;
    });
    // 分组分段：分组元数据由后端 /scenarios 下发（解析自脚本分组注释），前端不另维护分组表；
    // 过滤时自动展开命中分组、隐藏无命中分组；自定义行若命中脚本分组的键则自动归入该组
    //（与脚本同源，不自造归属），其余归预留的「自定义新增」组，同键只渲染一次
    const tuneEditGroups = computed(() => {
      const rows = tuneEditRows.value;
      const byKey = {};
      rows.forEach(r => { byKey[r.key] = r; });
      const q = tune.groupFilter.trim().toLowerCase();
      const hit = r => !q || r.key.toLowerCase().includes(q) ||
        (tune.notes[r.key] || "").toLowerCase().includes(q);
      const gs = tune.groups.length ? tune.groups
        : [{ key: "all", name: "全部参数", keys: rows.filter(r => !r.custom).map(r => r.key) },
           { key: "custom", name: "自定义新增", keys: [] }];
      const used = new Set(), out = [];
      const push = (key, name, rs) => {
        rs.forEach(r => used.add(r.key));
        if (q) rs = rs.filter(hit);
        if (!rs.length) return;
        out.push({ key, name, rows: rs,
          modified: rs.filter(r => r.modified && !r.deleted).length,
          deleted: rs.filter(r => r.deleted).length });
      };
      for (const g of gs) {
        // byKey 含自定义行：键命中脚本分组时自然路由入该组；custom 组只留未路由的
        if (g.key === "custom") { push(g.key, g.name, rows.filter(r => r.custom && !used.has(r.key))); continue; }
        push(g.key, g.name, (g.keys || []).map(k => byKey[k]).filter(Boolean));
      }
      // 分组元数据未覆盖的键（如脚本新增键但元数据未更新）归尾部兜底组
      push("_rest", "其他参数", rows.filter(r => !r.custom && !used.has(r.key)));
      return out;
    });
    // 默认展开：清单是编辑主工作区，已修改/高风险/删除行需保持可见；过滤时强制展开命中组
    const tuneGroupCollapsed = (g) => !tune.groupFilter.trim() && !!tune.groupCollapsed[g.key];
    const toggleTuneGroup = (g) => { tune.groupCollapsed[g.key] = !tune.groupCollapsed[g.key]; };
    // 结果区文件清单：以任务真实报告的路径为准，同路径借用预演 dry-run 的 upsert 分类；
    // 仅预演出现的路径标注「来自预演」，不猜测路径
    function tuneFilesFor(r) {
      const dry = (tune.dryResults.find(x => x.host === r.host) || {}).files || [];
      const map = new Map();
      (r.files || []).forEach(f => map.set(f.path, { ...f, src: "task" }));
      dry.forEach(f => {
        const cur = map.get(f.path);
        if (cur) {
          if (f.action === "upsert") cur.action = "upsert";
          if (f.existed && !cur.existed) cur.existed = true;
        } else map.set(f.path, { ...f, src: "preview" });
      });
      return [...map.values()];
    }
    // 提交体：空白（tab/连续空格）归一为单空格，与后端落盘/verify 语义一致；
    // 与推荐值相同的改值视为未修改；空值也提交由后端给出具体原因
    function tuneOverridePayload() {
      const overrides = {};
      for (const [k, raw] of Object.entries(tune.overrides)) {
        if (tune.deletes.includes(k)) continue;
        const v = String(raw).replace(/\s+/g, " ").trim();
        if (v !== tune.baseRecommend[k]) overrides[k] = v;
      }
      tune.customs.forEach(c => {
        if (!tune.deletes.includes(c.key)) overrides[c.key] = String(c.value).replace(/\s+/g, " ").trim();
      });
      return { overrides, deletes: [...tune.deletes] };
    }
    const tuneHasEdit = computed(() => {
      const p = tuneOverridePayload();
      return Object.keys(p.overrides).length > 0 || p.deletes.length > 0;
    });
    let tuneOvTimer = null;
    async function validateTuneOverrides() {
      const p = tuneOverridePayload();
      if (!Object.keys(p.overrides).length && !p.deletes.length) {
        tune.ovErrors = []; tune.ovWarnings = []; tune.ovRisk = []; return;
      }
      try {
        const r = await api("/api/systune/validate-overrides", "POST", {
          scenario: tune.scenario, recommend: tune.baseRecommend, nofile: tune.baseNofile,
          overrides: p.overrides, deletes: p.deletes,
        });
        tune.ovErrors = r.errors || []; tune.ovWarnings = r.warnings || []; tune.ovRisk = r.risk || [];
      } catch (e) { tune.ovErrors = [e.message]; }
    }
    watch(() => [tune.overrides, tune.deletes, tune.customs], () => {
      if (tuneOvTimer) clearTimeout(tuneOvTimer);
      tuneOvTimer = setTimeout(validateTuneOverrides, 300);   // 防抖镜像校验，与后端同规则
    }, { deep: true });
    function setTuneValue(key, val) {
      if (val === tune.baseRecommend[key]) delete tune.overrides[key];
      else tune.overrides[key] = val;
    }
    function resetTuneRow(r) {
      if (r.custom) tune.customs = tune.customs.filter(c => c.key !== r.key);
      else delete tune.overrides[r.key];
      tune.deletes = tune.deletes.filter(x => x !== r.key);
    }
    function deleteTuneRow(r) {
      if (r.custom) { resetTuneRow(r); return; }   // 自定义行删除=移除条目
      delete tune.overrides[r.key];
      if (!tune.deletes.includes(r.key)) tune.deletes.push(r.key);
    }
    const restoreTuneRow = (key) => { tune.deletes = tune.deletes.filter(x => x !== key); };
    const resetAllTune = () => resetTuneEdits(false);
    function addTuneCustom() {
      tune.editError = "";
      const k = tune.newKey.trim(), v = tune.newValue.replace(/\s+/g, " ").trim();
      if (!/^[a-z0-9][a-z0-9_-]*(\.[a-z0-9][a-z0-9_-]*)+$/.test(k) || k.length > 128) {
        tune.editError = "参数键不合法：小写字母/数字/下划线/连字符，点分段（如 net.core.somaxconn）"; return;
      }
      if (k in tune.baseRecommend || tune.customs.some(c => c.key === k)) {
        tune.editError = `${k} 已在清单中，请直接在该行修改`; return;
      }
      if (!v) { tune.editError = "请填写参数取值"; return; }
      if (!/^[A-Za-z0-9 _.-]+$/.test(v)) {
        tune.editError = "取值含非法字符（仅允许字母/数字/空格/._-，禁 shell 元字符）"; return;
      }
      tune.deletes = tune.deletes.filter(x => x !== k);
      tune.customs.push({ key: k, value: v });
      tune.newKey = ""; tune.newValue = "";
    }
    const tuneCleanParams = () => {
      const p = { hosts: cleanHosts(tune.hosts), scenario: tune.scenario, options: { ...tune.opts } };
      const ov = tuneOverridePayload();
      if (Object.keys(ov.overrides).length) p.options.overrides = ov.overrides;
      if (ov.deletes.length) p.options.deletes = ov.deletes;
      return p;
    };
    function validTune() {
      const err = validHosts(tune.hosts);
      if (err) { tune.error = err; return false; }
      if (!tune.scenario) { tune.error = "请选择调优场景"; return false; }
      return true;
    }
    async function runTuneDry() {
      tune.error = ""; if (!validTune()) return;
      const hasEdit = tuneHasEdit.value;
      if (hasEdit) {
        await validateTuneOverrides();
        if (tune.ovErrors.length) { tune.error = "自定义参数校验未通过：" + tune.ovErrors.join("；"); return; }
      }
      tune.dryRunning = true; tune.dryResults = [];
      try {
        const r = await api("/api/systune/dry-run", "POST", {
          params: tuneCleanParams(), recommend: tune.baseRecommend, nofile: tune.baseNofile,
        });
        tune.dryResults = r.results;
        if (!hasEdit) {   // 基线推荐仅由无覆盖 dry-run 写入（带覆盖时 recommend 已是覆盖后值）
          const ok = r.results.find(x => x.ok);
          tune.baseRecommend = ok ? (ok.recommend || {}) : {};
          tune.baseNofile = ok ? (ok.nofile || 0) : 0;
          resetTuneEdits(false);
        }
      } catch (e) { tune.error = e.message; }
      tune.dryRunning = false;
    }
    async function openTuneConfirm() {
      tune.error = ""; if (!validTune()) return;
      if (tuneHasEdit.value) {
        await validateTuneOverrides();
        if (tune.ovErrors.length) { tune.error = "自定义参数校验未通过：" + tune.ovErrors.join("；"); return; }
      }
      tune.confirmedRisk = false;
      tune.confirmShow = true;
    }
    async function submitTune() {
      tune.error = ""; tune.submitting = true;
      try {
        const r = await api("/api/systune/run", "POST", {
          params: tuneCleanParams(), confirmed: true,
          recommend: tune.baseRecommend, nofile: tune.baseNofile,
          confirmed_risk: tune.confirmedRisk,
        });
        tune.confirmShow = false;
        startTuneTask(r.task_id);
      } catch (e) { tune.error = e.message; }
      tune.submitting = false;
    }
    function startTuneTask(id) {
      tune.taskId = id; tune.status = "running"; tune.logs = []; tune.results = [];
      tuneLastSeq = 0;
      connectTuneWS(id);
      refreshRunning();
    }
    function applyTuneEvent(ev) {
      if (ev.type === "log") {
        tune.logs.push({ ts: ev.ts, message: ev.message, level: ev.level || "info" });
        if (tune.logs.length > 5000) tune.logs.splice(0, tune.logs.length - 5000);
      } else if (ev.type === "tune_result") {
        tune.results = tune.results.filter(x => x.host !== ev.host);
        tune.results.push(ev);
      } else if (ev.type === "done") {
        tune.status = ev.success ? "success" : (ev.cancelled ? "cancelled" : "failed");
        if (ev.error) tune.error = ev.error;
        refreshRunning();
        loadTuneBackups(true);   // 执行/回滚完成后自动刷新备份列表
      }
      tuneLastSeq = Math.max(tuneLastSeq, ev.seq || 0);
    }
    function closeTuneWS() {
      if (tuneWsRetry) { clearTimeout(tuneWsRetry); tuneWsRetry = null; }
      if (tuneWs) { tuneWs.onclose = null; tuneWs.close(); tuneWs = null; }
    }
    function connectTuneWS(id) {
      closeTuneWS();
      const proto = location.protocol === "https:" ? "wss" : "ws";
      tuneWs = new WebSocket(`${proto}://${location.host}/deploy/ws/tasks/${id}?after=${tuneLastSeq}`);
      tuneWs.onmessage = (m) => { try { applyTuneEvent(JSON.parse(m.data)); } catch (e) { /* ignore */ } };
      tuneWs.onclose = (ev) => {
        if (ev.code === 4401) { location.href = "/login?next=/deploy/"; return; }
        if (tune.taskId === id && tune.status === "running") {
          tuneWsRetry = setTimeout(async () => {
            // 断线期间的事件用 REST 分批补齐后再重连（与进度页同语义）
            try {
              while (true) {
                const r = await api(`/api/tasks/${id}/events?after=${tuneLastSeq}&limit=500`);
                r.events.forEach(applyTuneEvent);
                if (!r.has_more || !r.events.length) break;
              }
              const rec = await api(`/api/tasks/${id}`);
              if (rec.status !== "running" && tune.status === "running") tune.status = rec.status;
            } catch (e) { /* ignore */ }
            if (tune.taskId === id) connectTuneWS(id);
          }, 2000);
        }
      };
    }
    watch(() => tune.logs.length, () => {
      if (tuneAutoScroll.value) nextTick(() => {
        const el = tuneLogBox.value;
        if (el) el.scrollTop = el.scrollHeight;
      });
    });
    async function loadTuneBackups(quiet) {
      const ip = tune.backupHost || (tune.hosts.find(h => h.ip) || {}).ip || "";
      if (!ip) { if (!quiet) tune.backupsError = "请先填写目标主机"; return; }
      const h = tune.hosts.find(x => x.ip === ip);
      if (!h || !h.ssh_pass) { if (!quiet) tune.backupsError = "该主机未在上表填写 SSH 密码"; return; }
      tune.backupHost = ip; tune.backupsLoading = true; tune.backupsError = "";
      try {
        const r = await api("/api/systune/backups", "POST", { params: { hosts: cleanHosts([h]) } });
        tune.backups = r.backups; tune.backupsLoaded = true;
      } catch (e) { tune.backupsError = e.message; tune.backups = []; }
      tune.backupsLoading = false;
    }
    async function rollbackTune(b) {
      const h = tune.hosts.find(x => x.ip === tune.backupHost);
      if (!h) { alert("该主机不在上方主机表中，请先填写凭据"); return; }
      if (!confirm(`确认对 ${tune.backupHost} 回滚备份 ${b.name}？\n仅恢复配置文件，部分运行时参数（含 THP）需重启才还原。`)) return;
      tune.error = "";
      try {
        const r = await api("/api/systune/rollback", "POST",
          { params: { hosts: cleanHosts([h]) }, dir: b.path });
        startTuneTask(r.task_id);
      } catch (e) { tune.error = e.message; }
    }
    // 部署向导→系统调优推荐联动：仅预填主机与场景，不自动执行
    const tuneRecommend = computed(() => tune.recommend[wizard.component] || "");
    function gotoTuneFromWizard() {
      tune.hosts = cleanHosts(wizard.hosts);
      tune.scenario = tuneRecommend.value;
      tune.error = ""; tune.dryResults = []; resetTuneEdits(true);
      openView("tune");
    }

    // ---------------- 初始化 ----------------
    watch(baseView, (p) => {
      if (p === "history") loadHistory(1);
      if (["status", "teardown"].includes(p)) { loadHistory(1); loadDeployTasks(1); }
      if (p === "bundle") { loadBundles(1); loadBundleDir(); }
      if (p === "wizard") loadWizardBundles();
      if (p === "tune") loadTuneScenarios();
    });
    onMounted(async () => {
      try { Object.assign(meta, await api("/api/meta")); } catch (e) { /* ignore */ }
      resetParams(); resetBundleForm();
      loadHistory(); loadBundles(); loadBundleDir(); loadWizardBundles(); loadTuneScenarios();
      setInterval(refreshRunning, 5000);
    });

    // 页签适配层钩子：内核 render/refresh 回调 Vue 响应式态与各视图加载器
    window.DEPLOY_TAB_HOOKS = {
      setOpened: (keys) => { openedKeys.value = keys; },
      setActive: (key) => { activeKey.value = key; },
      title: (key) => {
        const p = pages.find(x => x.key === key.split(":")[0]);
        return p ? p.name : key;
      },
      refresh: (key) => {
        const b = key.split(":")[0];
        if (b === "progress") { const v = PROGRESS_VIEWS[key.slice(9)]; if (v) v.refresh(); return; }
        if (b === "history") refreshHistory();
        else if (b === "status") refreshStatus();
        else if (b === "teardown") refreshTeardown();
        else if (b === "bundle") { loadBundles(1); loadBundleDir(); }
        else if (b === "wizard") { loadWizardBundles(); if (wizard.step >= 3) loadConfPreview(); }
        else if (b === "tune") { loadTuneScenarios(); if (tune.backupHost) loadTuneBackups(); }
      },
    };

    return {
      activeKey, baseView, openedKeys, progressKeys, openView, openTask, onTaskDone, renameTab,
      pages, meta, runningId, submitting, modeCards, compName, etaText,
      wizard, curSpec, curMode, modeHint, hostRole, modeName, newHost, addHost,
      canAddHost, addLabel, canRemove, paramFields, packageFields, packageField, offlineField,
      summaryFields, clearMiss, testConn, gotoStep, submitDeploy, connChecking,
      dbTesting, dbTestResult, testDbConn,
      conf, loadConfPreview, isConfEdited, confEditedCount, restoreConf, refreshConf,
      statusText, hostStatusText, kindText,
      history, histPage, histTotal, loadHistory, histSize, depSize, bundleSize,
      deployTasks, depPage, depTotal, loadDeployTasks,
      statusTaskId, statusTitle, statusData, statusLoading, statusError, isPgStatus, loadStatus, quickStatus,
      refreshMark, refreshHistory, refreshStatus, refreshTeardown,
      tdComponent, tdHosts, teardownManual, quickTeardown, redeploy,
      bundles, bundlePage, bundleTotal, bundleComponent, bundleForm, bundleHelper, bundleSpecs, bundleFields,
      bundleError, submitBundle, loadBundles, bundleDir, loadBundleDir, saveBundleDir, pickBundles,
      bundlePickValue, pickBundle, offlineMissing,
      picker, loadFs, openPicker, pickFile,
      uploading, uploadInput, chooseUpload, onUploadFile,
      tune, tuneAutoScroll, tuneLogBox, tuneScenarioDesc, tuneScenarioDescOf, tuneHighRisk, tuneOptsText,
      runTuneDry, openTuneConfirm, submitTune, loadTuneBackups, rollbackTune,
      tuneRecommend, gotoTuneFromWizard,
      tuneEditRows, tuneHasEdit, setTuneValue, resetTuneRow, deleteTuneRow, restoreTuneRow,
      resetAllTune, addTuneCustom,
      tuneEditGroups, tuneGroupCollapsed, toggleTuneGroup, tuneFilesFor,
    };
  },
});

// 通用分页条：有数据即显示总数，单页时翻页按钮禁用；每页条数可调（10/20/30/40/50/100）
app.component("pager", {
  props: { page: { type: Number, default: 1 }, pageSize: { type: Number, default: 20 }, total: { type: Number, default: 0 } },
  emits: ["change", "size-change"],
  computed: { pages() { return Math.max(1, Math.ceil(this.total / this.pageSize)); } },
  template: `
    <div v-if="total > 0" class="pager">
      <button class="mini" :disabled="page <= 1" @click="$emit('change', page - 1)">上一页</button>
      <span>第 {{ page }} / {{ pages }} 页 · 共 {{ total }} 条</span>
      <button class="mini" :disabled="page >= pages" @click="$emit('change', page + 1)">下一页</button>
      <select :value="pageSize" @change="$emit('size-change', Number($event.target.value))">
        <option v-for="n in [10, 20, 30, 40, 50, 100]" :key="n" :value="n">{{ n }} 条/页</option>
      </select>
    </div>`,
});

// 密码输入框：带明文/密文切换小眼睛
app.component("pwd-input", {
  props: { modelValue: { type: String, default: "" }, placeholder: { type: String, default: "" } },
  emits: ["update:modelValue"],
  setup() { return { show: ref(false) }; },
  template: `
    <span class="pwd-wrap">
      <input :type="show ? 'text' : 'password'" :value="modelValue" :placeholder="placeholder"
             @input="$emit('update:modelValue', $event.target.value)">
      <button type="button" class="pwd-eye" tabindex="-1" :title="show ? '隐藏密码' : '显示密码'" @click="show=!show">
        <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2">
          <path d="M2 12s3.5-6.5 10-6.5S22 12 22 12s-3.5 6.5-10 6.5S2 12 2 12z"/>
          <circle cx="12" cy="12" r="2.6"/>
          <line v-if="show" x1="4" y1="20" x2="20" y2="4"/>
        </svg>
      </button>
    </span>`,
});

// 任务进度视图：每个页签一个实例（v-show 保活），自管状态/WS/日志翻页；
// 页签关闭组件卸载即断 WS；刷新 = 重拉任务与最新日志（重部署/取消等入口不变）
app.component("progress-view", {
  props: { taskId: { type: String, required: true }, active: Boolean },
  emits: ["title", "done"],
  setup(props, { emit }) {
    const task = reactive({
      id: props.taskId, title: "", kind: "", status: "running", percent: 0, stageLabel: "",
      hosts: {}, logs: [], error: "", bundle: "",
      createdAt: "", finishedAt: "", etaMinutes: 0,
    });
    const logInfo = reactive({ total: 0, hasEarlier: false, loading: false });
    const autoScroll = ref(true);
    const logBox = ref(null);
    let ws = null, wsRetry = null, lastSeq = 0, suppressScroll = false;
    // 剩余时间动态估算的时钟（15s 一跳，页签关闭即停）
    const now = ref(Date.now());
    let tick = null;
    const etaInfo = computed(() => {
      const start = parseTs(task.createdAt);
      if (!start) return "";
      if (task.status !== "running") {
        const end = parseTs(task.finishedAt) || now.value;
        return `耗时 ${fmtDur(Math.max(0, end - start))}`;
      }
      const elapsed = Math.max(0, now.value - start);
      // 进度≥5% 后按已耗时/进度外推；起步阶段用后端基准估算扣已耗时
      const remain = task.percent >= 5
        ? elapsed * (100 - task.percent) / task.percent
        : Math.max(60000, (task.etaMinutes || 10) * 60000 - elapsed);
      return `剩余约 ${fmtDur(remain)} · 预计 ${hmOf(now.value + remain)} 完成`;
    });

    function applyEvent(ev) {
      if (ev.type === "log") {
        task.logs.push({ ts: ev.ts, message: ev.message, level: ev.level || "info", seq: ev.seq || 0 });
        if (task.logs.length > 5000) task.logs.splice(0, task.logs.length - 5000);
      } else if (ev.type === "stage") {
        task.stageLabel = ev.label;
        if (typeof ev.percent === "number") task.percent = Math.max(task.percent, ev.percent);
      } else if (ev.type === "host_status") {
        task.hosts[ev.host] = { status: ev.status, detail: ev.detail || "" };
      } else if (ev.type === "done") {
        task.status = ev.success ? "success" : (ev.cancelled ? "cancelled" : "failed");
        task.error = ev.error || "";
        task.bundle = ev.bundle || "";
        if (!task.finishedAt) task.finishedAt = nowStr();
        if (ev.success) task.percent = 100;
        emit("done", task.kind);
      }
      lastSeq = Math.max(lastSeq, ev.seq || 0);
    }

    function closeWS() {
      if (wsRetry) { clearTimeout(wsRetry); wsRetry = null; }
      if (ws) { ws.onclose = null; ws.close(); ws = null; }
    }
    function connectWS(id) {
      closeWS();
      const proto = location.protocol === "https:" ? "wss" : "ws";
      ws = new WebSocket(`${proto}://${location.host}/deploy/ws/tasks/${id}?after=${lastSeq}`);
      ws.onmessage = (m) => { try { applyEvent(JSON.parse(m.data)); } catch (e) { /* ignore */ } };
      ws.onclose = (ev) => {
        if (ev.code === 4401) { location.href = "/login?next=/deploy/"; return; }
        if (task.id === id && task.status === "running") {
          wsRetry = setTimeout(async () => {
            // 断线期间的事件用 REST 分批补齐后再重连
            try {
              while (true) {
                const r = await api(`/api/tasks/${id}/events?after=${lastSeq}&limit=500`);
                r.events.forEach(applyEvent);
                if (!r.has_more || !r.events.length) break;
              }
              const rec = await api(`/api/tasks/${id}`);
              if (rec.status !== "running" && task.status === "running") task.status = rec.status;
            } catch (e) { /* ignore */ }
            if (task.id === id) connectWS(id);
          }, 2000);
        }
      };
    }

    async function load() {
      closeWS();
      const id = props.taskId;
      Object.assign(task, {
        id, title: "", kind: "", status: "running", percent: 0, stageLabel: "",
        hosts: {}, logs: [], error: "", bundle: "",
        createdAt: "", finishedAt: "", etaMinutes: 0,
      });
      lastSeq = 0;
      Object.assign(logInfo, { total: 0, hasEarlier: false, loading: false });
      try {
        const rec = await api(`/api/tasks/${id}`);
        task.title = rec.title; task.kind = rec.kind;
        task.createdAt = rec.created_at || ""; task.finishedAt = rec.finished_at || "";
        task.etaMinutes = rec.eta_minutes || 0;
        emit("title", rec.title);
        // 只拉最新一批日志，更早的按需向前翻页
        const r = await api(`/api/tasks/${id}/events?after=0&limit=300`);
        r.events.forEach(applyEvent);
        logInfo.total = r.total; logInfo.hasEarlier = r.has_earlier;
        if (rec.status !== "running") task.status = rec.status;
        // tail 截断时开头的 stage 事件可能不在首批里：已结束任务按状态补阶段文案
        if (rec.status !== "running" && !task.stageLabel)
          task.stageLabel = { success: "已完成", failed: "执行失败", cancelled: "已取消" }[rec.status] || "";
        if (rec.status === "running") connectWS(id);
        else if (rec.status === "success") task.percent = 100;
        if (rec.error && !task.error) task.error = rec.error;
      } catch (e) { task.error = e.message; task.status = "failed"; }
    }

    async function cancelTask() {
      if (!confirm("确认取消当前任务？已执行的步骤不会自动回滚。")) return;
      try { await api(`/api/tasks/${task.id}/cancel`, "POST"); } catch (e) { alert(e.message); }
    }

    async function loadEarlier() {
      const first = task.logs.find(l => l.seq);
      if (!first || logInfo.loading) return;
      logInfo.loading = true;
      try {
        const r = await api(`/api/tasks/${task.id}/events?before=${first.seq}&limit=300`);
        // 只回填日志行，不重放 stage/host 事件（避免回退当前进度状态）
        const older = r.events.filter(e => e.type === "log")
          .map(e => ({ ts: e.ts, message: e.message, level: e.level || "info", seq: e.seq || 0 }));
        suppressScroll = true;
        task.logs.unshift(...older);
        logInfo.hasEarlier = r.has_earlier;
      } catch (e) { /* ignore */ }
      logInfo.loading = false;
    }

    watch(() => task.logs.length, () => {
      if (suppressScroll) { suppressScroll = false; return; }
      if (autoScroll.value) nextTick(() => {
        const el = logBox.value;
        if (el) el.scrollTop = el.scrollHeight;
      });
    });
    // 重新激活页签时滚回日志底部（保活期间隐藏不滚动）
    watch(() => props.active, (on) => {
      if (on && autoScroll.value) nextTick(() => {
        const el = logBox.value;
        if (el) el.scrollTop = el.scrollHeight;
      });
    });
    onMounted(() => { PROGRESS_VIEWS[props.taskId] = { refresh: load }; load();
      tick = setInterval(() => { now.value = Date.now(); }, 15000); });
    onUnmounted(() => { delete PROGRESS_VIEWS[props.taskId]; closeWS();
      if (tick) { clearInterval(tick); tick = null; } });
    return { task, logInfo, autoScroll, logBox, loadEarlier, cancelTask, statusText, hostStatusText, etaInfo };
  },
  template: `
      <h1>任务进度 <small v-if="task.title">{{ task.title }}</small></h1>
      <div class="card">
        <div class="progress-head">
          <span :class="['status-badge', task.status]">{{ statusText(task.status) }}</span>
          <span class="stage-label">{{ task.stageLabel || '准备中' }}</span>
          <span class="percent">{{ task.percent }}%</span>
          <button v-if="task.status==='running'" class="mini danger" @click="cancelTask">取消任务</button>
        </div>
        <div v-if="task.createdAt" class="hint eta-hint">开始时间 {{ task.createdAt }}
          <template v-if="etaInfo"> · {{ etaInfo }}</template>
          <template v-if="task.status==='running' && task.etaMinutes"> · 预计耗时约 {{ task.etaMinutes }} 分钟</template>
        </div>
        <div class="bar"><div class="bar-in" :class="{fail: task.status==='failed'||task.status==='cancelled'}"
             :style="{width: task.percent+'%'}"></div></div>
        <div class="host-chips">
          <span v-for="(s,h) in task.hosts" :key="h" :class="['chip','host-'+s.status]">
            {{ h }} · {{ hostStatusText(s.status) }}<em v-if="s.detail">（{{ s.detail }}）</em>
          </span>
        </div>
        <p v-if="task.error" class="err-text">{{ task.error }}</p>
        <p v-if="task.bundle" class="ok-text">离线包已生成：{{ task.bundle }}</p>
      </div>
      <div class="card log-card">
        <div class="log-head">
          <b>执行日志</b>
          <label class="autoscroll"><input type="checkbox" v-model="autoScroll"> 自动滚动</label>
          <button class="mini" @click="task.logs=[]">清屏</button>
        </div>
        <div class="log-box" ref="logBox">
          <div v-if="logInfo.total" class="log-earlier">
            <button v-if="logInfo.hasEarlier" class="mini" :disabled="logInfo.loading" @click="loadEarlier">
              {{ logInfo.loading ? '加载中…' : '加载更早日志' }}
            </button>
            <span class="hint">已加载 {{ task.logs.length }} 条日志 / 共 {{ logInfo.total }} 条事件</span>
          </div>
          <div v-for="(l,i) in task.logs" :key="i" :class="['log-line', l.level]">
            <span class="log-ts">{{ l.ts }}</span>{{ l.message }}
          </div>
        </div>
      </div>`,
});

// 输入框通用清除：单例浮动「×」按钮（fixed 定位，焦点跟随当前输入框），不侵入任何
// 模板结构、自动覆盖 Vue 动态渲染的全部文本类 input/textarea。非空且聚焦时显示，
// 点击清空后派发 input+change 事件同步 v-model；避开密码「小眼睛」与数字框步进按钮。
(function initInputClear() {
  const SEL = "input:not([type=checkbox]):not([type=radio]):not([type=file])" +
    ":not([type=range]):not([type=color]):not([type=submit]):not([type=button])" +
    ":not([readonly]):not([disabled]), textarea:not([readonly]):not([disabled])";
  const match = (el) => !!el && !!el.matches && el.matches(SEL);
  const btn = document.createElement("button");
  btn.type = "button"; btn.className = "input-clear"; btn.tabIndex = -1;
  btn.title = "清空"; btn.textContent = "\u00d7";
  document.body.appendChild(btn);
  const hide = () => { btn.style.display = "none"; };
  // 目标优先取当前活动元素（mousedown 已 preventDefault，点击时焦点必在输入框），
  // 自动聚焦的输入框即使未触发 focusin 也能经 input 事件定位
  const target = () => match(document.activeElement) ? document.activeElement : null;
  const place = () => {
    const el = target();
    if (!el || !el.isConnected || !el.value) { hide(); return; }
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height || r.bottom < 0 || r.top > innerHeight) { hide(); return; }
    let right = 6;   // 距输入框右缘内缩量
    if (el.closest(".pwd-wrap")) right += 26;          // 避开密码明文/密文小眼睛
    if (el.type === "number") right += 18;             // 避开数字步进按钮
    btn.style.display = "block";
    btn.style.top = (r.top + Math.max(2, (r.height - 18) / 2)) + "px";
    btn.style.left = (r.right - right - 18) + "px";
  };
  document.addEventListener("focusin", (e) => { if (match(e.target)) place(); else hide(); });
  document.addEventListener("focusout", () => { setTimeout(() => { if (!target()) hide(); }, 0); });
  document.addEventListener("input", (e) => { if (match(e.target)) place(); }, true);
  document.addEventListener("scroll", () => place(), true);
  window.addEventListener("resize", () => place());
  btn.addEventListener("mousedown", (e) => e.preventDefault());   // 不抢焦点，清除后光标留原框
  btn.addEventListener("click", () => {
    const el = target();
    if (!el) return;
    el.value = "";
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
    el.focus();
    hide();
  });
})();

app.mount("#app");