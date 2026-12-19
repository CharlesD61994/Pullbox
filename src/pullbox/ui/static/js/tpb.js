/* TPB shelf. Keep draft state independent from issue polling and job updates. */
async function tpbApi(path, method = "GET", data) {
  const headers = JSON.parse(document.body.getAttribute("hx-headers") || "{}");
  const form = data instanceof FormData;
  if (data && !form) headers["Content-Type"] = "application/json";
  const response = await fetch("/api/v1/" + path, {
    method, headers, body: form ? data : JSON.stringify(data)
  });
  const result = await response.json();
  if (!response.ok) {
    const detail = result.detail || result.message;
    throw Error(Array.isArray(detail) ? detail.map(e => e.loc.slice(1).join(".") + " " + e.msg).join("; ") :
      (detail || "Request failed. Please reload and try again."));
  }
  return result;
}

function tpbRequest(path, method = "GET", data) {
  return tpbApi("tpb/" + path, method, data);
}

function tpbMetadataRepair(sid = null) {
  let timer, active = true;
  return {
    metadataReview: null, metadataBusy: false, metadataNotice: "",
    metadataState: {}, metadataConfigured: false,
    init() { this.refreshMetadataStatus(); },
    destroy() { active = false; clearTimeout(timer); },
    async refreshMetadataStatus() {
      clearTimeout(timer);
      try {
        const result = await tpbRequest("metadata/status");
        if (!active) return;
        this.metadataConfigured = result.configured;
        const previous = this.metadataState;
        this.metadataState = result;
        this.onMetadataStatus?.(previous, result);
      } catch(e) { if (active) this.metadataNotice = e.message; }
      if (active) timer = setTimeout(() => this.refreshMetadataStatus(),
        this.metadataRunning ? 2500 : 15000);
    },
    get metadataRunning() {
      return ["queued", "running"].includes(this.metadataState.manual?.phase);
    },
    async previewMetadata() {
      this.metadataBusy = true;
      this.metadataNotice = "";
      this.metadataReview = null;
      try {
        this.metadataReview = await tpbRequest("metadata/preview" + (sid == null ? "" : "?sid=" + sid));
      } catch(e) { this.metadataNotice = e.message; }
      finally { this.metadataBusy = false; }
    },
    async applyMetadata() {
      if (!this.metadataReview?.count || !confirm(
        "Apply these title and number changes in Komga, including any conflicting locked values? " +
        "Comic archives, reading progress and published TPBs will not be changed."
      )) return;
      this.metadataBusy = true;
      try {
        await tpbRequest("metadata/repair", "POST", {sid, token:this.metadataReview.token});
        this.metadataReview = null;
        this.metadataNotice = "";
        await this.refreshMetadataStatus();
      } catch(e) { this.metadataNotice = e.message; }
      finally { this.metadataBusy = false; }
    }
  };
}

function tpbPreferences() {
  return {
    options: {}, reader: "", message: "", ready: false, online:false,
    async init() {
      try {
        const data = await tpbRequest("settings");
        this.options = data.options;
        this.reader = data.reader;
        this.online = data.online;
        this.message = data.publication.status || "";
        this.ready = true;
      } catch (e) { this.message = e.message; }
    },
    async saveTPB() {
      let warning = this.options.in_place ?
        "Enable in-place publication? Once every page is verified, new indexed TPBs replace the original issue archives. Only the TPB remains. Issues Only reconstructs CBZs, which can differ from the originals. Keep an external backup. TPBs Only also moves uncollected issues to private recovery storage. Pullbox publishes in the background. No other application may write to the comics library." :
        "Apply TPB settings? Changes can replace or retire managed reader copies. Previously transferred issues remain in their TPBs until restored.";
      if (this.options.in_place && this.options.replace_referenced)
        warning += " This also authorizes replacing previously referenced archives included in verified TPBs. Disassembly creates managed CBZs; standalone referenced issues remain protected.";
      if (!confirm(warning)) return;
      try {
        await tpbRequest("settings", "PUT", this.options);
        this.message = "TPB settings saved.";
      } catch(e) { this.message = e.message; }
    }
  };
}

function tpbPublicationMode(data) {
  return data.mode || data.default_mode || "legacy";
}

function tpbInPlace(data) {
  return !!(data.in_place && ["tpbs","latest"].includes(tpbPublicationMode(data)));
}

function tpbAssemblyStatus(info, total, data) {
  if (info.progress != null)
    return info.progress >= total ? "Verifying archive…" : "Assembling " + info.progress + "/" + total + " issues";
  if (info.build.queued) return "Queued · preparing files";
  if (info.build.error) return info.build.status || "Assembly failed";
  if (info.published) return "Published · CBZ";
  if (info.build.file && tpbInPlace(data)) return "Awaiting publication";
  return info.build.status || (info.eligible ? "Ready to assemble" : "Waiting");
}

// Only abbreviate genuine consecutive issue numbers within the host series.
function tpbIssueRange(rows, sid) {
  const exact = rows.map(r => (r.series_id === sid ? "" : (r.series || "Other series") + " ") + "#" + r.number).join(", ");
  if (!rows.length) return { exact, short: "" };
  const runs = new Set(rows.filter(r=>r.series_id != null).map(r=>r.series_id));
  if (runs.size > 1) return { exact, short: "Multi-series" };
  if (rows.some(r=>r.series_id == null)) return {exact, short:"Pending catalogue"};
  if (!runs.has(sid)) return {exact, short:rows[0].series || "Related series"};
  const numbers = rows.map(r => String(r.number));
  const consecutive = numbers.every((n,i) => /^(0|[1-9][0-9]*)$/.test(n) &&
    Number.isSafeInteger(Number(n)) && (i===0 || Number(n)===Number(numbers[i-1])+1));
  const short = consecutive && numbers.length > 1 ? "#" + numbers[0] + "–" + numbers.at(-1) :
    numbers.slice(0,3).map(n=>"#"+n).join(", ") + (numbers.length>3 ? " +" + (numbers.length-3) : "");
  return {exact, short};
}

function tpbCardWarnings(g, data) {
  const notes = (g.blockers || []).filter(note =>
    !/^(Issue .*: (wanted|downloading|skipped), not owned\.|Issue .*: not yet catalogued or mapping needs review\.)$/i.test(note));
  if (g.rows?.some(r=>r.series_name && r.issue_id == null))
    notes.push("Related issue needs a catalogue match");
  if (g.missing_extras) notes.push("Missing extras: " + g.missing_extras);
  if (!g.cover.queued && !g.approved && /wrong edition|manual review|invalid|rejected/i.test(g.cover.status || ""))
    notes.push(g.cover.status);
  if (g.build.error) notes.push(g.build.status || "Assembly failed");
  if (g.status === "Awaiting publication" && g.publicationReason) notes.push(g.publicationReason);
  for (const tr of g.transfers || []) {
    if (tr.phase !== "retired") notes.push("Transfer · " + tr.phase);
    else if (tr.manifest !== g.build.manifest) notes.push("Published · rebuild not yet applied");
  }
  return [...new Set(notes)];
}

function tpbShelf(sid) {
  const copy = obj => JSON.parse(JSON.stringify(obj));
  const keyOf = b => b?.book_id ?? b?.volume;
  const label = b => b?.volume ? "TPB "+b.volume : b?.title || "TPB";
  const empty = () => ({volume:null,title:"",issues:[],confidence:"manual",language:"en",edition:"paperback"});
  let generation = 0, timer, active = true, toastTimer, activityId = 0;
  let pageURL = "", previousHash = "", previousScroll = 0, previousFocus = null, historyListener;
  let editorReturnHash = "", editorScroll = 0, editorFocus = null;
  const editorRoute = hash => hash === "#tpb-boundaries" ? "boundaries" :
    hash === "#tpb-publication" ? "publication" : "";
  const detailVolume = (hash) => {
    const match = /^#tpb-([1-9][0-9]*)$/.exec(hash || "");
    const volume = match ? Number(match[1]) : null;
    return Number.isSafeInteger(volume) ? volume : null;
  };
  const content = () => typeof document !== "undefined" ? document.getElementById("content") : null;
  const metadata = tpbMetadataRepair(sid);
  return {
    ...metadata,
    sid, shelf:{books:[],items:{},details:{}}, groups:[], loose:[], limit:50, classic:false, menu:false,
    selected:[], pendingSelected:[], expanded:{}, notice:"", error:"", busy:false, draft:[], index:0,
    searchBusy:false, actionBusy:false, discoveryBusy:false, manualTarget:null,
    raw:"", review:null, importNotice:"",
    editorPage:"", editorPanel:"list", editorReady:false, editorBaseline:"", editorModeBaseline:"",
    editorMenu:false, editorStale:false, editorSaved:"", issueCV:"", issueLocal:"", first:"", last:"", link:"",
    editingRevision:0, override:"", current:null, filterText:"",
    detailTab:"issues", detailMenu:false, detailLoaded:false, detailLoadError:"",
    transferReview:null, transferBusy:false,
    seriesTransferReview:null, seriesTransferMode:"latest", seriesTransferBusy:false,
    managementPanel:"menu", toast:null, activity:[], noticeKind:"", stagedDiscoveryVolumes:[], stagedDiscoveryIds:[], reorderMode:false, draggedBook:null, isbnLookup:null, isbnLookupBusy:false, proposalBusy:false, localMatchBusy:false, draftLocalItems:{}, lastRemovedBook:null,
    get metadataRunning() {
      return ["queued", "running"].includes(this.metadataState.manual?.phase);
    },
    init() {
      if (typeof window !== "undefined") {
        pageURL = window.location.pathname + window.location.search;
        this.current = detailVolume(window.location.hash);
        this.editorPage = editorRoute(window.location.hash);
        if (this.current === null && !this.editorPage) previousHash = window.location.hash;
        historyListener = event => {
          if (pageURL !== window.location.pathname + window.location.search) return;
          const next = detailVolume(window.location.hash);
          const nextEditor = editorRoute(window.location.hash);
          if (next === null && this.current === null && !this.editorPage && !nextEditor) return;
          // Keep all TPB views within the mounted series DOM.
          event.stopImmediatePropagation();
          if (this.editorPage) {
            if (nextEditor === this.editorPage) return;
            if (!this.canLeaveEditor()) {
              window.history.pushState({...window.history.state, pullboxTpbEditor:sid}, "", pageURL+"#tpb-"+this.editorPage);
              return;
            }
            this.leaveEditor();
            if (!nextEditor && next === this.current) return;
          }
          if (nextEditor) {
            this.openEditor(nextEditor);
          } else if (next === null) this.leaveDetail();
          else this.enterDetail(next, "issues");
        };
        window.addEventListener("popstate", historyListener, true);
      }
      metadata.init.call(this); this.reload();
    },
    destroy() {
      active = false; clearTimeout(timer); clearTimeout(toastTimer);
      metadata.destroy.call(this);
      if (historyListener && typeof window !== "undefined")
        window.removeEventListener("popstate", historyListener, true);
    },
    dismissToast() {
      if (toastTimer != null) clearTimeout(toastTimer);
      this.toast = null;
    },
    reportNotice(message, kind="info") {
      this.notice = message;
      this.noticeKind = kind;
      if (!message || kind === "progress") return;
      const entry = {id:++activityId, text:message, kind};
      if (this.activity[0]?.text !== message || this.activity[0]?.kind !== kind)
        this.activity = [entry, ...this.activity].slice(0,30);
      this.dismissToast();
      this.toast = entry;
      if (kind !== "warning" && typeof setTimeout === "function")
        toastTimer = setTimeout(() => { if (active && this.toast?.id === entry.id) this.toast = null; }, 6500);
    },
    onMetadataStatus(previous, result) {
      if ((result.manual?.sid == null || result.manual.sid === sid) &&
          ["queued","running"].includes(previous.manual?.phase) &&
          !["queued","running"].includes(result.manual?.phase) && result.manual?.status) {
        this.reportNotice(result.manual.status, result.manual.phase === "complete" ? "success" : "warning");
      }
    },
    get metadataAttention() {
      return !!(this.metadataNotice || this.metadataReview?.unmatched ||
        this.metadataReview?.trash === false ||
        ((this.metadataState.manual?.sid == null || this.metadataState.manual.sid === sid) &&
          ["failed","attention"].includes(this.metadataState.manual?.phase)) ||
        this.metadataState.automatic?.phase === "failed");
    },
    get activeSummary() {
      const tasks = [];
      if (this.discoveryBusy || ["queued","running"].includes(this.shelf.discovery?.phase)) tasks.push(this.shelf.discovery?.progress ?
        "Discovering TPBs · "+this.shelf.discovery.progress.checked+"/"+this.shelf.discovery.progress.isbns+" ISBNs" : "Discovering TPBs");
      if (this.metadataRunning || this.metadataBusy) tasks.push("Komga repair");
      if (this.groups.some(g=>g.cover.queued)) tasks.push("Finding covers");
      if (this.groups.some(g=>g.progress != null || g.build.queued)) tasks.push("Assembling");
      if (this.groups.some(g=>g.status === "Awaiting publication") && !["attention","blocked","failed"].includes(this.shelf.publication?.phase))
        tasks.push("Publishing");
      if (this.seriesTransferBusy) tasks.push("Verifying publication");
      if (this.searchBusy) tasks.push("Searching issues");
      if (this.noticeKind === "progress" && this.notice && !tasks.length) tasks.push(this.notice);
      return tasks.join(" · ");
    },
    get attentionSummary() {
      const warnings = [];
      if (["attention","failed"].includes(this.shelf.discovery?.phase)) warnings.push("Discovery needs review");
      if (["blocked","attention","failed"].includes(this.shelf.publication?.phase)) warnings.push("Library publication needs review");
      if (this.metadataAttention) warnings.push("Komga needs review");
      return warnings.join(" · ");
    },
    get managementTitle() {
      return ({menu:"Manage TPBs",publication:"Library publication",komga:"Komga metadata",activity:"Activity & results"})[this.managementPanel];
    },
    showManagement(panel="menu") {
      this.managementPanel = panel;
      this.menu = true;
      this.$refs.management.showModal();
      this.$refs.management.scrollTop = 0;
    },
    closeManagement() {
      if (this.$refs.management?.open) this.$refs.management.close();
      this.menu = false;
    },
    keyOf, bookLabel:label,
    caption(b) { return b.volume ? label(b)+" · "+(b.title || "Untitled") : (b.title || "Untitled"); },
    transferLabel(key) {
      const b = this.shelf.books.find(b=>keyOf(b)===key);
      return b ? label(b) : "TPB";
    },
    async reload() {
      const ticket = ++generation;
      clearTimeout(timer);
      try {
        const data = await tpbRequest(sid);
        if (ticket !== generation || !active) return;
        if (!data.enabled) { this.shelf.enabled=false; this.detailLoaded=true; return; }
        const assigned = new Set();
        this.groups = data.books.map(b => {
          const info = data.details[b.volume ?? b.book_id];
          const rows = b.issues.map((r,i) => {
            if (r.issue_id == null) return {...r,pending_key:keyOf(b)+"-"+i,number:r.number || "CV "+r.comicvine_id,
              series_id:r.series_name ? null : (r.series_id || sid),series:r.series_name || null,
              title:r.series_name ? "Awaiting catalogue match" : "Not yet catalogued",status:"Pending catalogue",kind:"issue",owned:false};
            assigned.add(r.issue_id);
            return info.invalid.includes(r.issue_id) ? {...r,title:"Mapping needs review",status:"missing"} : data.items[r.issue_id];
          });
          const owned = rows.filter(r => r.owned).length;
          const status = tpbAssemblyStatus(info, rows.length, data);
          if (info.published) this.expanded[keyOf(b)] = false;
          const range = tpbIssueRange(rows,sid);
          const g = {...b,...info,rows,owned,status,publicationDate:b.published,
            publicationReason:data.publication?.volumes?.[keyOf(b)] || "",range:range.exact,shortRange:range.short};
          return {...g,warnings:tpbCardWarnings(g,data)};
        });
        this.loose = Object.values(data.items).filter(r => r.series_id === sid && !assigned.has(r.issue_id))
          .sort((a,b) => Number(a.number)-Number(b.number));
        const oldDiscovery = this.shelf.discovery;
        this.shelf = data;
        this.syncEditor();
        if (["attention","failed"].includes(oldDiscovery?.phase) && !["attention","failed"].includes(data.discovery?.phase) &&
            this.toast?.kind === "warning" && this.toast.text === oldDiscovery.status)
          this.dismissToast();
        if (["queued","running"].includes(oldDiscovery?.phase) &&
            !["queued","running"].includes(data.discovery?.phase) && data.discovery?.status)
          this.reportNotice(data.discovery.status, data.discovery.phase === "completed" ? "success" : data.discovery.phase === "partial" ? "info" : "warning");
        this.detailLoaded = true; this.detailLoadError = "";
        const assembling = this.groups.some(g => g.build.queued || g.progress != null);
        const publishing = ["queued","running","review","deferred","waiting"].includes(data.publication?.phase)
          || this.groups.some(g => g.status === "Awaiting publication");
        const covers = this.groups.some(g => g.cover.queued);
        const discovering = ["queued","running"].includes(data.discovery?.phase);
        timer = setTimeout(() => this.reload(), assembling ? 1000 : (publishing || covers || discovering) ? 5000 : 45000);
      } catch(e) {
        if (ticket !== generation || !active) return;
        this.detailLoadError = e.message;
        if (this.activity[0]?.text !== e.message) this.reportNotice(e.message,"warning");
        // A temporary admission pause during publication must not stop live progress.
        timer = setTimeout(() => this.reload(), 5000);
      }
    },
    get group() { return this.groups.find(g => keyOf(g) === this.current || g.volume === this.current && this.current != null); },
    get publicationMode() {
      return ({legacy:"Legacy",issues:"Issues Only",tpbs:"TPBs Only",latest:"TPBs + Latest Issues"})[tpbPublicationMode(this.shelf)];
    },
    get managedPublication() { return tpbInPlace(this.shelf); },
    get book() { return this.draft[this.index]; },
    get editorItems() {
      const items={...this.shelf.items};
      for(const [id,local] of Object.entries(this.draftLocalItems || {})) {
        const live=items[id] || {};
        items[id]={...local,...live,external_candidates:[...new Set([
          ...(local.external_candidates || []),...(live.external_candidates || [])
        ])]};
      }
      return items;
    },
    get choices() {
      return Object.values(this.editorItems).filter(r =>
        this.label(r).toLowerCase().includes(this.filterText.toLowerCase())).slice(0,100);
    },
    label(r) {
      return (r.series || "Series " + r.series_id) + " #" + r.number +
        (r.kind && r.kind !== "issue" ? " · " + r.kind : "") + (r.title ? " · " + r.title : "");
    },
    refLabel(r, items=null) {
      items ||= this.editorPage ? this.editorItems : this.shelf.items;
      const item = items[r.issue_id] || Object.values(items).find(x => r.comicvine_id && r.comicvine_id === x.comicvine_id);
      if (r.series_name) return r.series_name+" #"+r.number+" · Pending catalogue";
      return item ? this.label(item) : (r.number ? "Issue #"+r.number : r.comicvine_id ? "Comic Vine "+r.comicvine_id : "Issue ID "+r.issue_id);
    },
    refOwnership(r, items=null) {
      items ||= this.editorItems;
      const item=items[r.issue_id] || Object.values(items).find(x=>r.comicvine_id && x.comicvine_id===r.comicvine_id);
      if (!item) return "";
      return item.owned ? (item.tpb_owned ? "Owned · in TPB" : "Owned") :
        item.ambiguous ? "Multiple files · check mapping" : "Not owned";
    },
    localChoices(r) {
      if (!r?.series_name) return [];
      const key=r.series_name.toLowerCase().match(/[\p{L}\p{N}_]+/gu)?.join(" ") || "";
      return Object.values(this.editorItems).filter(item=>
        item.external_candidates?.includes(key) && String(+item.number)===String(+r.number)
      ).sort((a,b)=>Number(b.owned)-Number(a.owned) || (b.series_year||0)-(a.series_year||0));
    },
    localChoiceLabel(item) {
      return this.label(item)+(item.series_year ? " · run "+item.series_year : "")+
        (item.issue_date ? " · "+item.issue_date : "")+" · "+(item.owned ? "Owned" : "Not owned");
    },
    async matchLocalIssue(i) {
      const ref=this.book?.issues?.[i];
      if (this.editorLocked || this.localMatchBusy || !ref?.series_name) return;
      const book=this.book, before=JSON.stringify(ref);
      this.localMatchBusy=true; this.error="";
      try {
        const result=await tpbRequest(sid+"/boundaries/local","POST",{ref:copy(ref)});
        if (this.editorLocked || this.book!==book || JSON.stringify(this.book.issues[i])!==before) return;
        this.draftLocalItems={...this.draftLocalItems,...result.items};
        if(result.match) this.assignLocalIssue(i,result.match.issue_id);
        else this.importNotice=Object.keys(result.items).length ? "Choose the correct local series run." : "No matching issue in the local catalogue.";
      } catch(e) { this.error=e.message; }
      finally { this.localMatchBusy=false; }
    },
    assignLocalIssue(i,id) {
      const ref=this.book?.issues?.[i];
      if (this.editorLocked || !ref?.series_name || !this.localChoices(ref).some(item=>item.issue_id===+id)) return;
      if(this.book.issues.some((r,j)=>j!==i && (r.issue_id===+id || (r.comicvine_id && r.comicvine_id===this.editorItems[id]?.comicvine_id)))) {
        this.error="This issue is already assigned to this TPB.";return;
      }
      const item=this.editorItems[id];
      this.book.issues.splice(i,1,{issue_id:item.issue_id,comicvine_id:item.comicvine_id,series_id:item.series_id,number:item.number});
      this.book.confidence="manual";
      this.importNotice="Local issue assigned to draft.";
      this.error="";
    },
    media(g, kind) {
      const file = kind === "cbz" ? g.build.file : kind === "thumb" ? g.cover.thumb : g.cover.file;
      return file ? "/api/v1/tpb/" + sid + "/file/" + keyOf(g) + "/" + kind + "?v=" + file : null;
    },
    actions(g, tab="issues") {
      if (!g) return;
      this.closeManagement();
      if (this.current === null && typeof window !== "undefined") {
        previousHash = window.location.hash;
        const state = {...window.history.state, pullboxTpbDetail: sid};
        window.history.pushState(state, "", pageURL + "#tpb-" + keyOf(g));
      } else if (typeof window !== "undefined" && this.current !== keyOf(g)) {
        window.history.replaceState(window.history.state, "", pageURL + "#tpb-" + keyOf(g));
      }
      this.enterDetail(keyOf(g), tab);
    },
    enterDetail(volume, tab="issues") {
      if (this.current === null) {
        previousScroll = content()?.scrollTop || 0;
        previousFocus = typeof document !== "undefined" ? document.activeElement : null;
      }
      this.current = volume;
      this.detailTab = tab; this.detailMenu = false;
      this.error = ""; this.notice = ""; this.noticeKind = ""; this.link = ""; this.transferReview=null;
      this.$nextTick(() => {
        this.$refs.detailHeading?.focus({preventScroll:true});
        if (content()) content().scrollTop = 0;
      });
    },
    closeDetail() {
      if (typeof window !== "undefined") {
        if (window.history.state?.pullboxTpbDetail === sid) {
          window.history.back();
          return;
        }
        window.history.replaceState(window.history.state, "", pageURL + previousHash);
      }
      this.leaveDetail();
    },
    leaveDetail() {
      this.current = null; this.detailMenu = false;
      this.error = ""; this.notice = ""; this.noticeKind = ""; this.link = ""; this.transferReview = null;
      this.$nextTick(() => {
        if (content()) content().scrollTop = previousScroll;
        if (previousFocus?.isConnected) previousFocus.focus({preventScroll:true});
      });
    },
    selectDetailTab(tab) {
      if (!["issues","cover","details"].includes(tab)) return;
      this.detailTab = tab; this.detailMenu = false;
    },
    moveDetailTab(key) {
      const tabs = ["issues","cover","details"];
      const index = tabs.indexOf(this.detailTab);
      const next = key === "Home" ? tabs[0] : key === "End" ? tabs.at(-1) :
        tabs[(index + (key === "ArrowLeft" ? -1 : 1) + tabs.length) % tabs.length];
      this.selectDetailTab(next);
      this.$nextTick(() => this.$refs.detailTabs?.querySelector('[aria-selected="true"]')?.focus());
    },
    async discoverTPBs() {
      if (this.discoveryBusy || ["queued","running"].includes(this.shelf.discovery?.phase)) return;
      this.discoveryBusy=true; this.notice=""; this.noticeKind="";
      try {
        const report=await tpbRequest(sid+"/discover","POST");
        this.shelf.discovery=report;
        await this.reload();
      } catch(e) {
        if (this.editorPage === "boundaries") this.error=e.message;
        this.reportNotice(e.message,"warning");
      }
      finally { this.discoveryBusy=false; }
    },
    async previewSeriesTransfer() {
      this.seriesTransferBusy=true; this.seriesTransferReview=null; this.notice=""; this.noticeKind="";
      try {
        this.seriesTransferReview=await tpbRequest(sid+"/transfer-series/preview?mode="+this.seriesTransferMode);
      } catch(e) { this.reportNotice(e.message,"warning"); }
      finally { this.seriesTransferBusy=false; }
    },
    async previewTransfer(g) {
      this.transferBusy=true; this.transferReview=null; this.error="";
      try {
        const data=await tpbRequest(sid+"/transfer/"+keyOf(g)+"/preview");
        if (this.current === keyOf(g)) this.transferReview=data;
      } catch(e) { this.error=e.message; }
      finally { this.transferBusy=false; }
    },
    async assembleVolume(volume=this.current) {
      // Resolve the card/modal volume explicitly; never assemble unrelated TPBs.
      const g = this.groups.find(item => keyOf(item) === volume || item.volume === volume && volume != null);
      if (this.actionBusy) return;
      if (!g || !g.eligible || g.build.queued || g.progress != null) {
        this.error = "This TPB is not eligible. Review assembly status."; this.reportNotice(this.error,"warning");
        return;
      }
      await this.execute("assemble", g);
    },
    async searchIssues(g, positions=null) {
      if (this.searchBusy || g.published) return;
      this.searchBusy=true; this.error=""; this.manualTarget=null;
      this.reportNotice("Preparing missing issues…","progress");
      try {
        const data = await tpbRequest(sid+"/prepare-issues","POST",
          {volume:keyOf(g),positions,revision:this.shelf.revision});
        const reports=[...data.notices];
        let warning=reports.length>0;
        for (const target of data.targets) {
          const label=target.series+" #"+target.number+(target.title ? " · "+target.title : "");
          if (target.review && !confirm("Catalogue match: "+label+". Search this individual issue?")) {
            reports.push(label+": catalogue match not confirmed"); warning=true; continue;
          }
          this.reportNotice("Searching "+label+"…","progress");
          try {
            const result=await tpbApi("issues/"+target.issue_id+"/download","POST");
            const messages={no_results:"No release matched", no_clients:"No search providers configured",
              source_unavailable:"Matching release could not be queued"};
            reports.push(label+": "+(result.message || result.error || messages[result.status] || result.status)
              +(result.notices?.length ? " · "+result.notices.join(" · ") : ""));
            if (!["downloading","queued","retry_pending","already_downloading","already_owned"].includes(result.status))
              warning=true;
            if (["no_results","source_unavailable","no_clients"].includes(result.status))
              this.manualTarget=target;
          } catch(e) { reports.push(label+": "+e.message); warning=true; this.manualTarget=target; }
        }
        this.reportNotice(reports.join(" · ") || "No eligible missing issues.",warning ? "warning" : "info");
        this.selected=[]; this.pendingSelected=[];
        await this.reload();
      } catch(e) { this.reportNotice(e.message,"warning"); }
      finally { this.searchBusy=false; }
    },
    async searchSelected() {
      if (this.searchBusy) return;
      // Snapshot selected positions first: catalogue hydration can revise the map.
      const selections=this.groups.filter(g=>!g.published).map(g=>({
        volume:keyOf(g), positions:g.rows.flatMap((r,i)=>
          !r.owned && (this.selected.map(String).includes(String(r.issue_id)) ||
            this.pendingSelected.includes(r.pending_key)) ? [i] : [])
      })).filter(g=>g.positions.length);
      const reports=[];
      let warning=false, manualTarget=null;
      for (const selection of selections) {
        const g=this.groups.find(item=>keyOf(item)===selection.volume);
        if (g) {
          await this.searchIssues(g,selection.positions); reports.push(this.notice);
          warning ||= this.noticeKind==="warning";
          manualTarget=this.manualTarget || manualTarget;
        }
      }
      this.manualTarget=manualTarget;
      this.reportNotice(reports.join(" · ") || "Select missing issues in a TPB.", warning ? "warning" : "info");
    },
    async execute(action,g=null,url="") {
      if (action === "approve" && !confirm("Approve this artwork for this edition? The existing local TPB may be rebuilt.")) return;
      if (action === "assemble" && (!g || g.build.file) && !confirm(g ?
        "Rebuild " + label(g) + " and refresh its managed reader copy?" :
        "Assemble eligible TPBs and refresh managed reader copies?")) return;
      if (this.actionBusy) return;
      if (g && keyOf(g) == null) {
        this.reportNotice("Save the collection before requesting an action.","warning");
        return;
      }
      this.actionBusy=true;
      this.error = "";
      this.reportNotice(action === "assemble" ?
        (g ? "Queuing " + label(g) + "…" : "Queuing eligible TPBs…") : "Working…","progress");
      try {
        const resp = await tpbRequest(sid + "/actions","POST",{action,revision:this.shelf.revision,
          volume:keyOf(g) ?? null,url,file:g?.cover.file || ""});
        this.reportNotice(action === "approve" ? "Cover approved." :
          action === "assemble" && g ? label(g) + " queued for assembly." :
          action === "find" ? (g ? "Cover search queued for " + label(g) + "." : "Cover search queued for " + resp.queued + " TPB(s).") :
          action === "restore" ? "Previous cover restored." : resp.queued + " queued","success");
        await this.reload();
        // Keep the dedicated page open after approval or restoring a cover.
      } catch(e) { this.error=e.message; this.reportNotice(e.message,"warning"); }
      finally { this.actionBusy=false; }
    },
    async upload(input) {
      if (!input.files.length) return;
      if (input.files[0].size > 20*1024*1024) {this.error="Cover must be at most 20 MiB."; return;}
      const body = new FormData();
      body.append("file",input.files[0]);
      this.error = "";
      try {
        await tpbRequest(sid+"/cover/"+this.current+"?revision="+this.shelf.revision,"POST",body);
        await this.reload();
        this.reportNotice("Cover preview uploaded.", "success");
      } catch(e) { this.error = e.message; }
      input.value = "";
    },
    get discoveryRunning() {
      return this.discoveryBusy || ["queued","running"].includes(this.shelf.discovery?.phase);
    },
    get editorDirty() {
      return this.editorReady && (JSON.stringify(this.draft) !== this.editorBaseline || this.override !== this.editorModeBaseline);
    },
    get editorLocked() {
      return !this.editorReady || this.busy || this.editorStale;
    },
    get editorTitle() {
      if (this.editorPage === "publication") return "Publication settings";
      if (this.review) return "Preview changes";
      if (this.editorPanel === "book") return "Edit " + label(this.book);
      if (this.editorPanel === "json") return "Series JSON";
      return "TPB Boundaries";
    },
    editorScrollTop() {
      this.$nextTick(() => {
        if (content()) content().scrollTop = 0;
        this.$refs.editorHeading?.focus({preventScroll:true});
      });
    },
    resetEditorDraft() {
      this.draft = copy(this.shelf.books);
      this.override = this.shelf.mode || "";
      this.editingRevision = this.shelf.revision;
      this.editorBaseline = JSON.stringify(this.draft);
      this.editorModeBaseline = this.override;
      this.editorReady = this.shelf.enabled !== false && this.shelf.revision != null;
      this.editorStale = false; this.review = null;
      this.stagedDiscoveryVolumes = []; this.stagedDiscoveryIds = [];
      this.reorderMode = false; this.draggedBook = null;
      this.isbnLookup = null; this.draftLocalItems={}; this.lastRemovedBook=null;
      this.index = 0;
    },
    syncEditor() {
      if (!this.editorPage) return;
      if (!this.editorReady) { this.resetEditorDraft(); return; }
      if (this.editingRevision === this.shelf.revision && this.editorModeBaseline === (this.shelf.mode || "")) return;
      if (this.editorDirty || this.review || this.busy) {
        this.editorStale = true; return;
      }
      const volume = keyOf(this.book);
      this.resetEditorDraft();
      if (this.editorPanel === "book") {
        const index = this.draft.findIndex(b => keyOf(b) === volume);
        if (index < 0) this.editorPanel = "list";
        else this.index = index;
      }
    },
    openEditor(page, volume, importing=false) {
      this.closeManagement();
      this.detailMenu = false;
      editorScroll = content()?.scrollTop || 0;
      editorFocus = typeof document !== "undefined" ? document.activeElement : null;
      this.editorPage = page; this.editorPanel = importing ? "json" : "list";
      this.editorMenu = false; this.error = ""; this.raw = ""; this.importNotice = ""; this.editorSaved = "";
      this.resetEditorDraft();
      if (page === "boundaries" && this.editorReady) {
        if (volume != null) {
          const index = this.draft.findIndex(b => keyOf(b) === volume);
          if (index >= 0) this.openBook(index);
        } else if (!importing && this.selected.length && !this.editorLocked) this.addBook();
      }
      this.editorScrollTop();
    },
    edit(volume, importing=false, publicationOnly=false) {
      if (this.editorPage) return;
      const page = publicationOnly ? "publication" : "boundaries";
      if (typeof window !== "undefined") {
        editorReturnHash = window.location.hash;
        window.history.pushState({...window.history.state,pullboxTpbEditor:sid}, "", pageURL+"#tpb-"+page);
      }
      this.openEditor(page, volume, importing);
    },
    canLeaveEditor() {
      return !this.busy && (!this.editorDirty || confirm("Discard unsaved TPB changes?"));
    },
    closeEditor() {
      if (!this.canLeaveEditor()) return;
      // Let popstate restore the underlying series or TPB without a second prompt.
      this.editorBaseline = JSON.stringify(this.draft);
      this.editorModeBaseline = this.override;
      if (typeof window !== "undefined") {
        if (window.history.state?.pullboxTpbEditor === sid) {
          window.history.back(); return;
        }
        window.history.replaceState(window.history.state, "", pageURL+editorReturnHash);
      }
      this.leaveEditor();
    },
    leaveEditor() {
      this.editorPage=""; this.editorPanel="list"; this.editorReady=false;
      this.editorMenu=false; this.editorStale=false; this.review=null; this.error="";
      this.$nextTick(() => {
        if (content()) content().scrollTop = editorScroll;
        if (editorFocus?.isConnected) editorFocus.focus({preventScroll:true});
      });
    },
    discardEditorDraft() {
      if (this.busy || (this.editorDirty && !confirm("Discard unsaved changes and reload the latest boundaries?"))) return;
      this.resetEditorDraft(); this.editorPanel="list"; this.raw=""; this.error=""; this.importNotice="";
      this.editorScrollTop();
    },
    openBook(index) {
      if (this.editorLocked || !this.draft[index] || this.editorPage !== "boundaries") return;
      this.index=index; this.editorPanel="book"; this.editorMenu=false;
      this.isbnLookup=null; this.externalSeries=""; this.externalNumber="";
      this.first=""; this.last=""; this.issueLocal=""; this.issueCV=""; this.filterText=""; this.error="";
      this.editorScrollTop();
    },
    doneBook() {
      this.editorPanel="list"; this.editorMenu=false; this.error=""; this.editorScrollTop();
    },
    showEditorJSON() {
      if (this.editorLocked || this.editorPage !== "boundaries") return;
      this.editorPanel="json"; this.editorMenu=false; this.error=""; this.editorScrollTop();
    },
    draftRange(b) {
      if (b.issue_range?.length) return "#"+b.issue_range.join("–");
      const group = this.groups.find(g => keyOf(g) === keyOf(b));
      const original = this.shelf.books.find(item => keyOf(item) === keyOf(b));
      if (group && original && JSON.stringify(original.issues) === JSON.stringify(b.issues)) return group.shortRange;
      return (b.issues || []).length+" issues";
    },
    async discoverFromBoundaries() {
      if (this.editorPage !== "boundaries" || this.editorLocked || this.editorDirty || this.review) return;
      this.error=""; this.editorSaved=""; await this.discoverTPBs();
    },
    firstPrimary(b) {
      if (b.issue_range?.length) return Number(b.issue_range[0]);
      return Math.min(...(b.issues || []).filter(r=>{
        const local=this.shelf.items?.[r.issue_id];
        return (r.series_id ?? local?.series_id)===sid && (!local?.kind || local.kind==="issue") &&
          (r.number ?? local?.number)!=null;
      }).map(r=>Number(r.number ?? this.shelf.items?.[r.issue_id]?.number)).filter(Number.isFinite));
    },
    insertInReadingOrder(book) {
      // Respect a custom existing sequence instead of sorting the entire map.
      const first = b => this.firstPrimary(b);
      const ordered = this.draft.every((b,i)=>!i || first(this.draft[i-1]) <= first(b));
      const i = ordered ? this.draft.findIndex(b=>first(b)>first(book)) : -1;
      const at = i < 0 ? this.draft.length : i;
      this.draft.splice(at,0,book);
      return at;
    },
    moveBook(i,j) {
      if (this.editorLocked || i===j || i<0 || j<0 || i>=this.draft.length || j>=this.draft.length) return;
      this.draft.splice(j,0,this.draft.splice(i,1)[0]);
    },
    stageDiscoveryProposal(proposal, editing=false) {
      if (this.editorPage !== "boundaries" || this.editorPanel !== "list" ||
          this.editorLocked || this.review || this.proposalBusy || this.discoveryRunning) return;
      const book = copy(proposal.book);
      if (this.stagedDiscoveryVolumes.includes(keyOf(book))) return;
      // Explicit user approval is manual confirmation, not new catalogue evidence.
      book.confidence = "manual";
      let i = this.draft.findIndex(b => keyOf(b) === keyOf(book) ||
        (book.volume != null && b.volume === book.volume) || (book.isbn && b.isbn === book.isbn));
      if (i < 0) i=this.insertInReadingOrder(book);
      else {
        const old = this.draft[i];
        this.draft[i] = {...book, ...old, isbn:old.isbn || book.isbn,
          issues:book.issues, confidence:"manual", evidence:book.evidence};
        delete this.draft[i].issue_range;
      }
      this.stagedDiscoveryVolumes.push(keyOf(this.draft[i]));
      if (proposal.id) this.stagedDiscoveryIds.push(proposal.id);
      this.importNotice = "Suggestion added to draft. Preview and confirm to save.";
      this.error="";
      if (editing) this.openBook(i);
    },
    async rejectDiscoveryProposal(proposal) {
      if (this.editorLocked || this.editorDirty || this.discoveryRunning || this.proposalBusy) return;
      this.proposalBusy=true; this.error="";
      try {
        await tpbRequest(sid+"/discovery/reject","POST",{revision:this.editingRevision,proposal_id:proposal.id});
        await this.reload();
        this.importNotice=proposal.existing ? "Existing boundaries kept." : "Suggestion dismissed.";
      } catch(e) { this.error=e.message; }
      finally { this.proposalBusy=false; }
    },
    async findBoundaryISBN() {
      if (this.editorLocked || this.isbnLookupBusy || !this.book?.isbn?.trim()) return;
      const book=this.book, code=book.isbn;
      this.isbnLookupBusy=true; this.isbnLookup=null; this.error="";
      try {
        const result=await tpbRequest(sid+"/boundaries/isbn","POST",{isbn:code});
        if (this.book===book && this.book.isbn===code) this.isbnLookup=result;
      } catch(e) { this.error=e.message; }
      finally { this.isbnLookupBusy=false; }
    },
    useISBNContents(option) {
      if (this.editorLocked || !this.isbnLookup || !this.book) return;
      if (this.book.isbn.replace(/[-\s]/g,"")!==this.isbnLookup.isbn &&
          this.book.isbn.replace(/[-\s]/g,"").length!==10) return;
      const found=copy(option.book), old=this.book;
      if (this.draft.some((b,i)=>i!==this.index && (b.isbn===found.isbn ||
          (found.volume!=null && b.volume===found.volume)))) {
        this.error="This ISBN or volume is already in the draft. Edit that TPB instead."; return;
      }
      if ((old.issues?.length || old.issue_range) && !confirm("Replace this draft's collected issues with the ISBN result?")) return;
      const wasSaved=this.shelf.books.some(b=>keyOf(b)!=null && keyOf(b)===keyOf(old));
      const merged={...found,...old,title:old.title || found.title,isbn:found.isbn,
        volume:old.volume ?? found.volume, issues:found.issues,
        publisher:old.publisher || found.publisher, published:old.published || found.published,
        publisher_cover:old.publisher_cover || found.publisher_cover,
        confidence:"manual",evidence:found.evidence};
      if (old.book_id==null) {
        if (wasSaved && old.volume!=null) delete merged.book_id;
        else merged.book_id=found.book_id;
      }
      delete merged.issue_range;
      this.draft.splice(this.index,1);
      if (wasSaved) this.draft.splice(this.index,0,merged);
      else this.index=this.insertInReadingOrder(merged);
      this.stagedDiscoveryVolumes.push(keyOf(merged));
      this.draftLocalItems={...this.draftLocalItems,...(option.items || {})};
      this.isbnLookup=null; this.error="";
      this.importNotice="ISBN contents loaded. Check series identity, issues and position before saving.";
    },
    async loadJSONFile(event) {
      const file=event.target.files?.[0];
      if (!file || this.editorLocked) return;
      try {
        if (file.size>2*1024*1024) throw Error("JSON file is too large (maximum 2 MB).");
        this.raw=await file.text();
        this.importJSON();
      } catch(e) { this.error=e.message; }
      finally { event.target.value=""; }
    },
    get editorCoverGroup() {
      // Cover jobs belong to the saved edition, never to an unsaved ISBN/title
      // or to a different TPB that happens to have the same draft volume number.
      const b = this.book;
      if (!b) return null;
      const saved = this.shelf.books.find(item => keyOf(item) === keyOf(b));
      const editionFields = ["volume","title","isbn","collection_cv","publisher","published",
        "language","edition","publisher_cover"];
      if (!saved || editionFields.some(k => String(saved[k] ?? "") !== String(b[k] ?? ""))) return null;
      return this.groups.find(g => keyOf(g) === keyOf(saved)) || null;
    },
    get editorCoverSearching() {
      return this.groups.filter(g => g.cover.queued).length;
    },
    get editorMissingCovers() {
      // Same eligibility as the existing batch find endpoint.
      return this.groups.filter(g => !g.cover.file || !(g.isbn || g.isbn_info?.isbn)).length;
    },
    get editorBatchCoverDisabled() {
      return !!(this.editorLocked || this.editorDirty || this.review || this.actionBusy ||
        !this.shelf.batch || this.editorCoverSearching || !this.editorMissingCovers);
    },
    get editorBookCoverDisabled() {
      return !!(this.editorLocked || this.review || this.actionBusy ||
        !this.editorCoverGroup || this.editorCoverGroup?.cover.queued);
    },
    async findBoundaryCovers() {
      if (this.editorPage !== "boundaries" || this.editorPanel !== "list" || this.editorBatchCoverDisabled) return;
      this.editorMenu=false;
      await this.execute("find");
    },
    async boundaryCoverAction(action="find") {
      if (this.editorPage !== "boundaries" || this.editorPanel !== "book" ||
          this.editorBookCoverDisabled || !["find","approve","restore"].includes(action)) return;
      const g = this.editorCoverGroup;
      if (action === "approve" && (!g.cover.file || g.approved)) return;
      if (action === "restore" && !g.can_restore) return;
      await this.execute(action,g);
    },
    addBook() {
      if (this.editorLocked || this.editorPage !== "boundaries") return;
      this.draft.push({...empty(),issues:this.selected.map(id => ({issue_id:+id}))});
      this.openBook(this.draft.length - 1);
    },
    addRef(ref) {
      delete this.book.issue_range;
      this.book.issues ||= [];
      this.book.issues.push(ref);
    },
    addExternalRef() {
      if (this.editorLocked || !this.externalSeries?.trim() || !/^\d+$/.test(this.externalNumber?.trim())) return;
      this.addRef({series_name:this.externalSeries.trim(),number:this.externalNumber.trim()});
      this.externalSeries=""; this.externalNumber="";
    },
    replaceExternal(i, cv) {
      if (this.editorLocked || !this.book?.issues?.[i]?.series_name ||
          !Number.isSafeInteger(Number(cv)) || Number(cv) <= 0) return;
      this.book.issues.splice(i,1,{comicvine_id:Number(cv)});
      this.book.confidence="manual";
    },
    removeBook() {
      if (this.editorLocked || this.editorPage!=="boundaries" || !this.book) return;
      // This is a reversible local draft edit. Do not depend on a browser
      // confirm dialog, and never remove a published file here.
      const key=keyOf(this.book), staged=this.stagedDiscoveryVolumes.includes(key);
      this.lastRemovedBook={book:copy(this.book),index:this.index,staged};
      this.editorPanel="list";
      this.draft.splice(this.index,1);
      this.stagedDiscoveryVolumes=this.stagedDiscoveryVolumes.filter(v=>v!==key);
      this.index=0; this.isbnLookup=null; this.doneBook();
      this.importNotice="TPB removed from draft. Preview and confirm to save.";
    },
    undoRemoveBook() {
      if(this.editorLocked || !this.lastRemovedBook) return;
      const {book,index,staged}=this.lastRemovedBook;
      if(this.draft.some(b=>(keyOf(book)!=null && keyOf(b)===keyOf(book)) ||
          (book.isbn && b.isbn===book.isbn))) {
        this.error="This TPB is already in the draft.";return;
      }
      this.draft.splice(Math.min(index,this.draft.length),0,book);
      if(staged) this.stagedDiscoveryVolumes.push(keyOf(book));
      this.lastRemovedBook=null; this.importNotice="TPB restored to draft.";this.error="";
    },
    move(i,j) {
      const list = this.book.issues;
      if (j >= 0 && j < list.length) list.splice(j,0,list.splice(i,1)[0]);
    },
    importJSON() {
      if (this.editorLocked || this.editorPage !== "boundaries") return;
      try {
        const data = JSON.parse(this.raw);
        const books = Array.isArray(data) ? data : data.books;
        if (!Array.isArray(books) || books.some(b => !b || typeof b !== "object" || (b.issues && !Array.isArray(b.issues)))) throw Error("Expected a list of TPBs.");
        this.index=0; this.draft=books; this.stagedDiscoveryVolumes=[]; this.stagedDiscoveryIds=[]; this.lastRemovedBook=null; this.draftLocalItems={}; this.error="";
        this.importNotice=books.length+" TPBs loaded into the draft. Preview changes before saving.";
        this.editorPanel="list"; this.editorScrollTop();
      } catch(e) { this.error=e.message; }
    },
    exportJSON() {
      const books = copy(this.draft);
      for (const book of books) {
        const group = this.groups.find(g => keyOf(g) === keyOf(book) && g.title === book.title &&
          g.edition === book.edition && g.publisher === book.publisher && g.language === book.language);
        if (!book.isbn && group?.isbn_info?.isbn) book.isbn = group.isbn_info.isbn;
        if (book.issues) book.issues = book.issues.map(r => r.comicvine_id ? {comicvine_id:r.comicvine_id} : r);
      }
      this.raw = JSON.stringify({books},null,2);
      const a = document.createElement("a");
      a.href = URL.createObjectURL(new Blob([this.raw],{type:"application/json"}));
      a.download = "series-"+sid+"-tpbs.json"; a.click();
      setTimeout(() => URL.revokeObjectURL(a.href),1000);
    },
    discoveryDraftConflicts(books) {
      const staged = new Set(this.stagedDiscoveryVolumes || []);
      if (!staged.size) return [];
      const seen = new Map(), conflicts = new Set();
      for (const b of books) for (const r of b.issues || []) {
        const keys = [];
        if (r.issue_id != null) keys.push("id:"+r.issue_id);
        if (r.comicvine_id != null) keys.push("cv:"+r.comicvine_id);
        if (r.number != null && r.series_id != null) keys.push("series:"+r.series_id+":"+r.number);
        if (r.series_name) keys.push("name:"+r.series_name.toLowerCase()+":"+r.number);
        for (const key of keys) {
          const other = seen.get(key);
          if (other != null && other !== keyOf(b) && (staged.has(other) || staged.has(keyOf(b))))
            conflicts.add(label(books.find(row=>keyOf(row)===other))+" and "+label(b)+": "+this.refLabel(r));
          seen.set(key,keyOf(b));
        }
      }
      return [...conflicts];
    },
    async preview() {
      if (this.editorLocked || !this.editorPage || this.review) return;
      this.error=""; this.editorSaved=""; this.busy=true;
      const body={books:copy(this.draft),mode:this.override || null,revision:this.editingRevision};
      if (this.stagedDiscoveryIds.length) body.reviewed_proposals=[...this.stagedDiscoveryIds];
      for (const b of body.books) {
        if (b.volume === "") b.volume=null;
        if (!b.published) delete b.published;
        if (!b.collection_cv) delete b.collection_cv;
      }
      try {
        const data = await tpbRequest(sid+"/boundaries","POST",body);
        const conflicts = this.discoveryDraftConflicts(data.books);
        if (conflicts.length) throw Error("Resolve overlapping issues before saving: "+conflicts.join(" · "));
        this.review = {...data,body};
        this.editorScrollTop();
      } catch(e) { this.error=e.message; }
      finally { this.busy=false; }
    },
    async saveMap() {
      if (!this.review || this.editorLocked || !this.editorPage) return;
      const {token,body} = this.review;
      this.busy=true; this.error="";
      try {
        await tpbRequest(sid+"/boundaries","POST",{...body,token});
        const message = this.editorPage === "publication" ? "Publication settings saved." : "TPB boundaries saved.";
        this.review=null; this.editorPanel="list"; this.editorReady=false;
        this.editorSaved=message; this.importNotice=""; this.reportNotice(message,"success");
        this.selected=[]; await this.reload(); this.editorScrollTop();
      } catch(e) { this.reportNotice(e.message,"warning"); this.error=e.message; }
      finally { this.busy=false; }
    }
  };
}
