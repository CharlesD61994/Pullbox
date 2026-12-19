// Regression for Alpine x-bind on optional asynchronous TPB state.
// The shipped Alpine converts undefined dotted expressions to "", which
// still sets the HTML disabled boolean attribute. Binding must return false.
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { readFileSync } = require("node:fs");
const { resolve } = require("node:path");
const vm = require("node:vm");

const root = resolve(__dirname, "../..");
const template = readFileSync(resolve(root, "src/pullbox/ui/templates/partials/tpb_shelf.html"), "utf8");
const editorTemplate = readFileSync(resolve(root, "src/pullbox/ui/templates/partials/tpb_editor.html"), "utf8");
const source = readFileSync(resolve(root, "src/pullbox/ui/static/js/tpb.js"), "utf8");

function disabledBinding(handler) {
  const tag = template.match(/<button\b[^>]*@click="[^"]*"[^>]*>/g)
    .find(tag => tag.includes('@click="' + handler + '"'));
  assert.ok(tag, "Missing button: " + handler);
  const expression = tag.match(/:disabled="([^"]+)"/)?.[1];
  assert.ok(expression, "Missing disabled binding: " + handler);
  return (group, actionBusy = false) =>
    vm.runInNewContext(expression, { group, g: group, actionBusy });
}

test("individual Assemble is explicitly enabled when the build has no queue record", () => {
  const disabled = disabledBinding("assembleVolume()");
  assert.equal(disabled({ eligible: true, build: {} }), false);
  assert.equal(disabled({ eligible: true, build: { queued: false } }), false);
  assert.equal(disabled({ eligible: true, build: { file: "existing.cbz" } }), false);
  assert.equal(disabled({ eligible: true, build: { queued: true } }), true);
  assert.equal(disabled({ eligible: false, build: {} }), true);
  assert.equal(disabled({ eligible: true, build: {} }, true), true);
  assert.equal(disabled({ eligible: true, build: {}, progress: 0 }), true);
  const direct = disabledBinding("assembleVolume(keyOf(g))");
  assert.equal(direct({ eligible: true, build: {} }), false);
  assert.equal(direct({ eligible: true, build: { queued: true } }), true);
  assert.equal(direct({ eligible: true, build: {}, progress: 3 }), true);
});

test("cover and ISBN actions remain enabled until actually queued", () => {
  for (const handler of ["execute('find_isbn',group)", "execute('find',group)"]) {
    const disabled = disabledBinding(handler);
    assert.equal(disabled({ cover: {} }), false);
    assert.equal(disabled({ cover: { queued: false } }), false);
    assert.equal(disabled({ cover: { queued: true } }), true);
  }
});

test("individual Assemble sends only the selected TPB and reports confirmation", async () => {
  const calls = [];
  const context = vm.createContext({
    confirm: () => { throw Error("A first assembly should not require a rebuild confirmation"); },
  });
  vm.runInContext(source, context);
  context.tpbRequest = async (path, method, data) => {
    calls.push({ path, method, ...data });
    return { queued: 1 };
  };
  const component = context.tpbShelf(42);
  component.groups = [
    { volume: 1, eligible: true, build: {}, cover: {} },
    { volume: 2, eligible: true, build: {}, cover: {} },
  ];
  component.shelf.revision = 7;
  component.current = 1;
  component.reload = async () => {};
  // Direct button must queue its own volume rather than the last opened modal.
  await component.assembleVolume(2);
  assert.deepEqual(calls, [{
    path: "42/actions", method: "POST", action: "assemble", revision: 7,
    volume: 2, url: "", file: "",
  }]);
  assert.equal(component.notice, "TPB 2 queued for assembly.");
  assert.equal(component.actionBusy, false);

  component.current = 1;
  await component.assembleVolume();
  assert.equal(calls[1].volume, 1);
  component.groups[1].build.queued = true;
  await component.assembleVolume(2);
  assert.equal(calls.length, 2);
  assert.match(component.error, /not eligible/);
});


test("status distinguishes queued, copied issues, verification, local and published", () => {
  const context = vm.createContext({});
  vm.runInContext(source, context);
  const status = context.tpbAssemblyStatus;
  const local = { in_place: false, default_mode: "legacy" };
  const managed = { in_place: true, default_mode: "latest" };
  assert.equal(status({build: {}, eligible: true}, 6, local), "Ready to assemble");
  assert.equal(status({build: {queued: true}}, 6, managed), "Queued · preparing files");
  assert.equal(status({build: {}, progress: 0}, 6, managed), "Assembling 0/6 issues");
  assert.equal(status({build: {}, progress: 3}, 6, managed), "Assembling 3/6 issues");
  assert.equal(status({build: {}, progress: 6}, 6, managed), "Verifying archive…");
  const built = {build: {file: "example.cbz", status: "Locally assembled"}};
  assert.equal(status(built, 6, local), "Locally assembled");
  assert.equal(status(built, 6, managed), "Awaiting publication");
  assert.equal(status(built, 6, {...managed, mode: "legacy"}), "Locally assembled");
  assert.equal(status({...built, published: true}, 6, managed), "Published · CBZ");
  assert.equal(status({...built, published: true, progress: 2}, 6, managed), "Assembling 2/6 issues");
  assert.equal(status({build: {error: true, status: "Failed"}}, 6, managed), "Failed");
});

test("Komga repair previews and submits the exact reviewed series token", async () => {
  const calls = [];
  const context = vm.createContext({confirm: () => true});
  vm.runInContext(source, context);
  context.tpbRequest = async (path, method, data) => {
    calls.push({ path, method, ...data });
    return {count: 2, token: "review-token"};
  };
  const component = context.tpbMetadataRepair(42);
  component.refreshMetadataStatus = async () => {};
  await component.previewMetadata();
  assert.equal(component.metadataReview.count, 2);
  await component.applyMetadata();
  assert.equal(calls[0].path, "metadata/preview?sid=42");
  assert.deepEqual(calls[1], {
    path: "metadata/repair", method: "POST", sid: 42, token: "review-token"
  });
  assert.equal(component.metadataReview, null);
});

test("issue ranges abbreviate consecutive integers only and retain full cross-series order", () => {
  const context = vm.createContext({});
  vm.runInContext(source, context);
  const range = context.tpbIssueRange;
  const rows = numbers => numbers.map(number=>({series_id:42,number,series:"Batman"}));
  assert.equal(range(rows([1,2,3,4,5,6]),42).short,"#1–6");
  assert.equal(range(rows([7,9,10,12]),42).short,"#7, #9, #10 +1");
  assert.equal(range(rows(["1","1.5","2"]),42).short,"#1, #1.5, #2");
  assert.equal(range(rows(["01","02"]),42).short,"#01, #02");
  assert.equal(range(rows([4,3,2]),42).short,"#4, #3, #2");
  const mixed=range([...rows([15]),{series_id:99,series:"Annual",number:1},...rows([16])],42);
  assert.equal(mixed.short,"Multi-series");
  assert.equal(mixed.exact,"#15, Annual #1, #16");
});

test("compact cards retain actionable cover, mapping, file and publication warnings", () => {
  const context = vm.createContext({});
  vm.runInContext(source, context);
  const warnings = context.tpbCardWarnings;
  const g = {cover:{status:"Low resolution"},build:{file:"built.cbz",manifest:"new"},
    approved:false,published:false,status:"Awaiting publication",publicationReason:"Needs verification",
    blockers:["Mapping needs review"],missing_extras:"Annual",transfers:[{phase:"retired",manifest:"old"}]};
  assert.deepEqual(Array.from(warnings(g,{in_place:true,mode:"latest"})),[
    "Mapping needs review","Missing extras: Annual","Needs verification",
    "Published · rebuild not yet applied",
  ]);
  assert.deepEqual(Array.from(warnings({cover:{status:"Existing cover manually approved"},approved:true,
    build:{manifest:"same"},published:true,transfers:[{phase:"retired",manifest:"same"}]},{})),[]);
  assert.ok(!warnings({cover:{queued:true},build:{file:"local.cbz"}},{in_place:false}).includes(
    "Local CBZ only · original issues retained"));
});

test("shelf management retains the original series Komga confirmation and transient activity", async () => {
  const calls = [];
  const context = vm.createContext({confirm:()=>true});
  vm.runInContext(source, context);
  context.tpbRequest = async (path,method,data) => {
    calls.push({path,method,...data});
    return {count:2,token:"series-token"};
  };
  const component = context.tpbShelf(42);
  component.refreshMetadataStatus = async ()=>{};
  await component.previewMetadata();
  await component.applyMetadata();
  assert.equal(calls[0].path,"metadata/preview?sid=42");
  assert.equal(calls[1].sid,42);
  assert.equal(calls[1].token,"series-token");
  component.metadataState = {manual:{phase:"running",sid:42}};
  assert.equal(component.metadataRunning,true);
  component.onMetadataStatus(component.metadataState,{manual:{phase:"complete",sid:42,status:"2/2 repaired"}});
  assert.equal(component.toast.text,"2/2 repaired");
  component.dismissToast();
  assert.equal(component.toast,null);
  assert.equal(component.activity[0].text,"2/2 repaired");
  component.onMetadataStatus({manual:{phase:"running"}},{manual:{phase:"complete",sid:43,status:"Other series"}});
  assert.equal(component.toast,null);
});

test("management dialog retains existing actions and read-only publication preview", () => {
  for (const handler of ["execute('assemble')","execute('find')",
    "previewSeriesTransfer()","edit(undefined,false,true)","searchSelected()","searchIssues(g)","assembleVolume(keyOf(g))"])
    assert.ok(template.includes('@click="'+handler+'"'),handler);
  assert.match(template,/x-ref="management"/);
  assert.doesNotMatch(template,/Edit TPB boundaries|Import series JSON|@click="discoverTPBs\(\)"/);
  assert.match(template,/metadata_inherited = true/);
  assert.match(template,/Preview only\. Use this token for offline recovery\./);
  assert.match(template,/group\.warnings/);
});

function detailNavigation(initialHash = "", initialState = {htmx:true}) {
  const listeners = new Map();
  let focusRestored = false;
  const content = {scrollTop: 620};
  const focus = {isConnected:true,focus:() => { focusRestored=true; }};
  const document = {getElementById:id=>id==="content" ? content : null,activeElement:focus};
  const location = {pathname:"/series/42",search:"?issue_sort=number",hash:initialHash};
  const originalURL = location.pathname+location.search;
  let index = 0;
  const stack = [{url:originalURL+initialHash,state:initialState}];
  const activate = i => {
    index=i;
    location.hash = new URL(stack[i].url,"https://example.test").hash;
  };
  const dispatch = () => {
    let stopped = false;
    listeners.get("popstate")?.({stopImmediatePropagation:()=>{stopped=true;}});
    return stopped;
  };
  const history = {
    get state() {return stack[index].state;},
    pushState(state,unused,url) {stack.splice(index+1); stack.push({state,url}); activate(index+1);},
    replaceState(state,unused,url) {stack[index]={state,url}; activate(index);},
    back() {if(index>0) {activate(index-1); return dispatch();}},
    forward() {if(index+1<stack.length) {activate(index+1); return dispatch();}},
  };
  const window = {location,history,addEventListener:(name,fn,capture)=>{assert.equal(capture,true);listeners.set(name,fn);},
    removeEventListener:(name,fn,capture)=>{assert.equal(capture,true);assert.equal(listeners.get(name),fn);listeners.delete(name);}};
  const context = vm.createContext({window,document,setTimeout:()=>1,clearTimeout:()=>{},confirm:()=>true});
  vm.runInContext(source,context);
  context.tpbRequest=async()=>({configured:true});
  const component=context.tpbShelf(42);
  component.reload=async()=>{};
  component.$nextTick=fn=>fn();
  component.$refs={management:{open:false},editorHeading:{focus(){}},
    detailHeading:{focus(){}},detailTabs:{querySelector:()=>({focus(){}})}};
  component.groups=[{volume:1,eligible:true,build:{file:"t.cbz"},cover:{}},{volume:2,eligible:true,build:{},cover:{}}];
  component.shelf.books=[{volume:1,title:"One",issues:[]},{volume:2,title:"Two",issues:[]}];
  component.shelf.revision=7;
  component.shelf.enabled=true;
  component.init();
  return {component, context, history, location, content, listeners, focusRestored:()=>focusRestored};
}

test("TPB navigation uses same-series history and restores the exact shelf scroll and focus", () => {
  const t=detailNavigation();
  const c=t.component;
  c.expanded[2]=true;
  c.actions(c.groups[0],"cover");
  assert.equal(c.current,1);
  assert.equal(c.detailTab,"cover");
  assert.equal(t.location.hash,"#tpb-1");
  assert.equal(t.location.search,"?issue_sort=number");
  assert.equal(t.content.scrollTop,0);
  assert.equal(t.history.state.pullboxTpbDetail,42);
  assert.equal(t.history.state.htmx,true);
  c.selectDetailTab("details");
  c.closeDetail();
  assert.equal(c.current,null);
  assert.equal(t.content.scrollTop,620);
  assert.equal(t.focusRestored(),true);
  assert.equal(c.expanded[2],true);
  assert.equal(t.location.hash,"");
  assert.equal(t.history.forward(),true);
  assert.equal(c.current,1);
  assert.equal(c.detailTab,"issues");
  assert.equal(t.content.scrollTop,0);
  c.destroy();
  assert.equal(t.listeners.has("popstate"),false);
});

test("a refreshed bookmarked TPB opens directly and its return button stays in the series", () => {
  const t=detailNavigation("#tpb-2",null);
  assert.equal(t.component.current,2);
  t.component.closeDetail();
  assert.equal(t.component.current,null);
  assert.equal(t.location.hash,"");
  assert.equal(t.location.pathname,"/series/42");
  assert.equal(t.location.search,"?issue_sort=number");
  t.component.destroy();
});

test("editing boundaries and approving covers preserve the dedicated TPB page", async () => {
  const t=detailNavigation();
  const c=t.component;
  c.actions(c.groups[0],"cover");
  c.edit(1);
  assert.equal(c.current,1);
  assert.equal(c.detailTab,"cover");
  assert.equal(c.editorPage,"boundaries");
  assert.equal(c.editorPanel,"book");
  assert.equal(t.location.hash,"#tpb-boundaries");
  assert.equal(c.draft[c.index].volume,1);
  c.closeEditor();
  assert.equal(c.editorPage,"");
  assert.equal(t.location.hash,"#tpb-1");
  const calls=[];
  t.context.tpbRequest=async(path,method,data)=>{calls.push({path,method,...data});return {queued:1};};
  await c.execute("approve",c.groups[0]);
  assert.equal(c.current,1);
  assert.equal(c.detailTab,"cover");
  assert.equal(calls[0].volume,1);
  assert.equal(calls[0].action,"approve");
  assert.equal(c.notice,"Cover approved.");
  c.selectDetailTab("issues");
  c.moveDetailTab("ArrowRight");
  assert.equal(c.detailTab,"cover");
  c.moveDetailTab("End");
  assert.equal(c.detailTab,"details");
  c.destroy();
});

test("dedicated detail panels preserve download, boundaries, cover and recovery controls",()=>{
  const css = readFileSync(resolve(root,"src/pullbox/ui/static/css/tpb-shelf.css"),"utf8");
  const seriesPage = readFileSync(resolve(root,"src/pullbox/ui/templates/pages/series_detail.html"),"utf8");
  assert.match(template,/<section class="tp-detail-page"/);
  assert.doesNotMatch(template,/<dialog x-ref="actions"/);
  assert.match(template,/role="tablist"/);
  for (const tab of ["issues","cover","details"])
    assert.match(template,new RegExp('id="tp-panel-{{ series.id }}-'+tab+'"'));
  for (const handler of ["assembleVolume()","edit(keyOf(group))","execute('find',group)","execute('find_isbn',group)","execute('approve',group)","execute('restore',group)","execute('find',group,link)","previewTransfer(group)","searchIssues(group,[i])"])
    assert.ok(template.includes(handler),handler);
  assert.match(template,/:href="media\(group,'cbz'\)" hx-boost="false"/);
  assert.match(template,/Recovery token<input readonly :value="tr.token"/);
  assert.match(template,/Confirmation token<input readonly :value="transferReview.token"/);
  assert.match(template,/Preview only\. No file has been removed\./);
  assert.match(css,/\.series-domain-page:has\(> \.tp-shelf\[data-detail-open="true"\]\)/);
  assert.match(seriesPage,/class="series-domain-page/);
});

test("boundaries has one direct discovery action, a single JSON entry and independent publication settings", () => {
  assert.match(editorTemplate,/<section class="tp-editor-page"/);
  assert.doesNotMatch(editorTemplate,/<dialog/);
  assert.match(editorTemplate,/editorPanel==='list'/);
  assert.match(editorTemplate,/@click="discoverFromBoundaries\(\)"[^>]*Discover TPBs now/);
  assert.match(editorTemplate,/@click="preview\(\)">Preview changes/);
  assert.match(editorTemplate,/@click="showEditorJSON\(\)">Import \/ export JSON/);
  assert.match(editorTemplate,/editorPage==='publication' && !review/);
  for (const handler of ["addBook()","removeBook()","addRef({issue_id:+issueLocal})","addRef({comicvine_id:issueCV})",
    "move(i,i-1)","move(i,i+1)","importJSON()","exportJSON()","saveMap()","doneBook()"])
    assert.ok(editorTemplate.includes(handler), handler);
});

test("Done keeps edits in a detached draft and saving submits the reviewed map and revision once", async () => {
  const t=detailNavigation(), c=t.component;
  const calls=[];
  t.context.tpbRequest=async(path,method,data)=>{
    calls.push({path,method,data:JSON.parse(JSON.stringify(data))});
    if(!data.token) return {books:data.books,items:{},token:"review-token"};
    return {revision:8};
  };
  c.reload=async()=>{c.shelf.revision=8;c.shelf.books=[{volume:1,title:"Changed",issues:[]},{volume:2,title:"Two",issues:[]}];c.syncEditor();};
  c.edit();
  assert.equal(c.editorPanel,"list");
  c.openBook(0);
  c.book.title="Changed";
  c.doneBook();
  assert.equal(c.editorPanel,"list");
  assert.equal(c.editorDirty,true);
  assert.equal(c.shelf.books[0].title,"One");
  assert.equal(calls.length,0);
  await c.preview();
  assert.equal(c.review.token,"review-token");
  assert.equal(calls[0].data.revision,7);
  assert.equal(calls[0].data.books[0].title,"Changed");
  await c.saveMap();
  assert.equal(calls.length,2);
  assert.deepEqual(calls[1].data,{...calls[0].data,token:"review-token"});
  assert.equal(c.editorPage,"boundaries");
  assert.equal(c.editorDirty,false);
  assert.equal(c.editorSaved,"TPB boundaries saved.");
  assert.equal(c.review,null);
  c.destroy();
});

test("discovery works on an empty map, updates a clean draft, and cannot overwrite edits", async()=>{
  const t=detailNavigation(), c=t.component;
  c.shelf.books=[];
  c.edit();
  assert.equal(c.draft.length,0);
  assert.equal(c.editorPanel,"list");
  const calls=[];
  t.context.tpbRequest=async(path,method)=>{calls.push({path,method});return {phase:"queued"};};
  c.reload=async()=>{
    c.shelf.discovery={phase:"completed",status:"One TPB discovered"};
    c.shelf.revision=8;c.shelf.books=[{volume:1,title:"Discovered",issues:[]}];
    c.syncEditor();
  };
  await c.discoverFromBoundaries();
  assert.deepEqual(calls,[{path:"42/discover",method:"POST"}]);
  assert.equal(c.draft[0].title,"Discovered");
  c.openBook(0);c.book.title="My edit";c.doneBook();
  await c.discoverFromBoundaries();
  assert.equal(calls.length,1);
  c.shelf.revision=9;
  c.shelf.books=[{volume:1,title:"New map",issues:[]}];c.syncEditor();
  assert.equal(c.draft[0].title,"My edit");
  assert.equal(c.editorStale,true);
  await c.preview();assert.equal(calls.length,1);
  c.discardEditorDraft();
  assert.equal(c.draft[0].title,"New map");
  assert.equal(c.editorDirty,false);
  assert.equal(c.editorStale,false);
  c.destroy();
});

test("publication mode previews original boundaries, ignoring selection and without adding a volume",async()=>{
  const t=detailNavigation(),c=t.component;
  const calls=[];
  t.context.tpbRequest=async(path,method,data)=>{calls.push({path,method,data:JSON.parse(JSON.stringify(data))});return {books:data.books,items:{},token:"mode-token"};};
  c.selected=[11];
  c.edit(undefined,false,true);
  assert.equal(c.editorPage,"publication");
  assert.equal(t.location.hash,"#tpb-publication");
  assert.equal(c.draft.length,2);
  c.addBook();assert.equal(c.draft.length,2);
  c.override="issues";
  await c.preview();
  assert.equal(calls[0].data.mode,"issues");
  assert.deepEqual(calls[0].data.books,c.shelf.books);
  c.destroy();
});

test("leave and browser Back protect an unsaved draft and return to the original series",()=>{
  const t=detailNavigation(),c=t.component;
  c.edit();c.openBook(0);c.book.title="Changed";c.doneBook();
  t.context.confirm=()=>false;
  c.closeEditor();assert.equal(c.editorPage,"boundaries");
  t.history.back();assert.equal(c.editorPage,"boundaries");
  assert.equal(t.location.hash,"#tpb-boundaries");
  assert.equal(c.draft[0].title,"Changed");
  t.context.confirm=()=>true;
  c.closeEditor();assert.equal(c.editorPage,"");assert.equal(t.location.hash,"");
  assert.equal(t.content.scrollTop,620);
  assert.equal(t.history.forward(),true);
  assert.equal(c.editorPage,"boundaries");assert.equal(c.draft[0].title,"One");
  c.destroy();
});

test("JSON import is only a draft, and a failed save retains the exact review for retry",async()=>{
  const t=detailNavigation(),c=t.component;
  c.edit();c.showEditorJSON();
  c.raw='{"books":[{"volume":3,"title":"Three","issue_range":[13,17]}]}';
  c.importJSON();assert.equal(c.editorPanel,"list");assert.equal(c.editorDirty,true);
  let requests=0;
  t.context.tpbRequest=async(path,method,data)=>{
    requests++;
    if(data.token) throw Error("Save failed.");
    return {books:data.books,items:{},token:"token"};
  };
  await c.preview();assert.equal(c.review.body.books[0].volume,3);
  await c.saveMap();
  assert.equal(requests,2);assert.equal(c.editorPage,"boundaries");assert.equal(c.review.token,"token");
  assert.equal(c.error,"Save failed.");assert.equal(c.busy,false);
  c.destroy();
});


test("named external issues retain the series label and manual assignment retains reading order", () => {
  const t=detailNavigation(), c=t.component;
  c.shelf.books[0].issues=[{issue_id:11},{series_name:"Series 2026 Annual",number:"1",issue_id:null},{issue_id:12}];
  c.edit();
  c.openBook(0);
  assert.equal(c.refLabel(c.book.issues[1]),"Series 2026 Annual #1 · Pending catalogue");
  c.replaceExternal(1,0);
  assert.equal(c.book.issues[1].series_name,"Series 2026 Annual");
  c.replaceExternal(1,123456);
  assert.equal(c.book.issues[0].issue_id,11);
  assert.equal(c.book.issues[1].comicvine_id,123456);
  assert.equal(c.book.issues[2].issue_id,12);
  assert.equal(c.book.confidence,"manual");
  assert.equal(c.shelf.books[0].issues[1].series_name,"Series 2026 Annual");
  assert.equal(c.editorDirty,true);
  c.destroy();
});

test("Boundaries batch cover search queues missing saved covers without navigating or editing", async()=>{
  const t=detailNavigation(),c=t.component;
  const calls=[];
  t.context.tpbRequest=async(path,method,data)=>{
    calls.push({path,method,...data});return {queued:2};
  };
  c.shelf.batch=true;
  c.edit();
  const baseline=JSON.stringify(c.draft);
  assert.equal(c.editorBatchCoverDisabled,false);
  c.editorMenu=true;
  await c.findBoundaryCovers();
  assert.deepEqual(calls,[{path:"42/actions",method:"POST",action:"find",revision:7,volume:null,url:"",file:""}]);
  assert.equal(c.editorMenu,false);
  assert.equal(t.location.hash,"#tpb-boundaries");
  assert.equal(c.editorPanel,"list");
  assert.equal(JSON.stringify(c.draft),baseline);
  c.groups[0].cover.queued=true;
  assert.equal(c.editorBatchCoverDisabled,true);
  await c.findBoundaryCovers();
  assert.equal(calls.length,1);
  c.groups[0].cover.queued=false;
  c.openBook(0);c.book.title="Edited";c.doneBook();
  await c.findBoundaryCovers();
  assert.equal(calls.length,1);
  assert.equal(c.editorDirty,true);
  c.discardEditorDraft();
  c.groups.forEach(g=>{g.cover.file="cover.jpg";g.isbn="9781799505556";});
  assert.equal(c.editorMissingCovers,0);
  assert.equal(c.editorBatchCoverDisabled,true);
  c.shelf.batch=false;
  c.groups[0].cover.file="";
  assert.equal(c.editorBatchCoverDisabled,true);
  c.destroy();
});

test("Boundaries individual cover actions use the saved edition and preserve an unsaved issue order",async()=>{
  const t=detailNavigation(),c=t.component;
  const calls=[];
  t.context.tpbRequest=async(path,method,data)=>{
    calls.push({path,method,...data});return {queued:1};
  };
  c.shelf.books[1].isbn="9781799505556";
  c.edit();c.openBook(1);
  c.book.issues.push({issue_id:12});
  assert.equal(c.editorDirty,true);
  assert.equal(c.editorBookCoverDisabled,false);
  const draft=JSON.stringify(c.draft);
  await c.boundaryCoverAction();
  assert.deepEqual(calls,[{path:"42/actions",method:"POST",action:"find",revision:7,volume:2,url:"",file:""}]);
  assert.equal(t.location.hash,"#tpb-boundaries");
  assert.equal(c.editorPanel,"book");
  assert.equal(JSON.stringify(c.draft),draft);
  c.groups[1].cover.queued=true;
  await c.boundaryCoverAction();
  assert.equal(calls.length,1);
  c.groups[1].cover.queued=false;
  c.groups[1].cover.file="preview.jpg";
  await c.boundaryCoverAction("approve");
  assert.equal(calls[1].action,"approve");
  assert.equal(calls[1].volume,2);
  assert.equal(calls[1].file,"preview.jpg");
  await c.boundaryCoverAction("restore");
  assert.equal(calls.length,2);
  c.groups[1].can_restore=true;
  await c.boundaryCoverAction("restore");
  assert.equal(calls[2].action,"restore");
  c.book.isbn="9781799508410";
  assert.equal(c.editorBookCoverDisabled,true);
  await c.boundaryCoverAction();
  assert.equal(calls.length,3);
  c.doneBook();c.addBook();
  assert.equal(c.editorCoverGroup,null);
  await c.boundaryCoverAction();
  assert.equal(calls.length,3);
  c.destroy();
});

test("Boundaries cover actions are accessible from the list toolbar and individual book panel",()=>{
  assert.match(editorTemplate,/@click="findBoundaryCovers\(\)"/);
  assert.match(editorTemplate,/@click="boundaryCoverAction\(\)"/);
  assert.match(editorTemplate,/@click="boundaryCoverAction\('approve'\)"/);
  assert.match(editorTemplate,/@click="boundaryCoverAction\('restore'\)"/);
});

test("low resolution alone never triggers a TPB warning but invalid covers still do",()=>{
  const context=vm.createContext({});
  vm.runInContext(source,context);
  const warnings=context.tpbCardWarnings;
  const group={cover:{status:"Low resolution",file:"cover.jpg"},approved:false,build:{}};
  assert.deepEqual(Array.from(warnings(group,{})),[]);
  for(const status of ["Cover missing","Rate limited","Provider unavailable"])
    assert.deepEqual(Array.from(warnings({...group,cover:{status}},{})),[]);
  for(const status of ["Wrong edition","Manual review required"])
    assert.ok(warnings({...group,cover:{status}},{}).includes(status));
  assert.ok(warnings({...group,blockers:["Annual missing"]},{}).includes("Annual missing"));
});

test("single annual search uses the external issue ID and retains a useful failure",async()=>{
  const context=vm.createContext({confirm:()=>true});
  vm.runInContext(source,context);
  const calls=[];
  const c=context.tpbShelf(42);
  c.shelf.revision=3;
  c.reload=async()=>{};
  const annual={issue_id:92,series:"Series Annual",number:"1",review:true};
  context.tpbRequest=async(path,method,body)=>{
    calls.push([path,method,JSON.parse(JSON.stringify(body))]);
    return {targets:[annual],notices:[]};
  };
  context.tpbApi=async(path,method)=>{
    calls.push([path,method]);return {status:"no_results"};
  };
  await c.searchIssues({volume:5},[2]);
  assert.deepEqual(calls,[
    ["42/prepare-issues","POST",{volume:5,positions:[2],revision:3}],
    ["issues/92/download","POST"],
  ]);
  assert.equal(c.manualTarget,annual);
  assert.equal(c.toast.kind,"warning");
  assert.match(c.toast.text,/Series Annual #1: No release matched/);
  assert.equal(c.searchBusy,false);
  context.tpbRequest=async()=>({targets:[],notices:["Annual: no exact match"]});
  await c.searchIssues({volume:5},[2]);
  assert.equal(c.toast.kind,"warning");
  assert.match(c.toast.text,/no exact match/);
  assert.equal(c.searchBusy,false);
});

test("suggested corrections stage a draft without saving existing books", () => {
  const context = vm.createContext({});
  vm.runInContext(source, context);
  const c = context.tpbShelf(42);
  const old = {volume:3,title:"The Dark Path",isbn:"9781779528537",publisher_cover:"old-cover",issues:[{number:"19"}]};
  c.shelf = {revision:7,books:[old],discovery:{phase:"attention",proposals:[
    {book:{volume:3,title:"The Dark Path",isbn:old.isbn,issues:[{number:"16"}],confidence:"verified",evidence:"Printed index"}},
    {book:{volume:4,title:"Rise of the Superwoman",issues:[{number:"19"}],confidence:"verified"}}
  ]}};
  c.editorPage="boundaries"; c.editorPanel="list";
  c.editorScrollTop=()=>{};
  c.resetEditorDraft();
  c.stageDiscoveryProposal(c.shelf.discovery.proposals[0]);
  assert.equal(c.draft.length,1);
  assert.equal(c.draft[0].issues[0].number,"16");
  assert.equal(c.draft[0].publisher_cover,"old-cover");
  assert.equal(c.shelf.books[0].issues[0].number,"19");
  assert.equal(c.editorDirty,true);
  c.stageDiscoveryProposal(c.shelf.discovery.proposals[1]);
  assert.equal(c.draft.length,2);
  assert.equal(c.draft[1].confidence,"manual");
});

test("suggested corrections detect residual overlaps before save", () => {
  const context = vm.createContext({});
  vm.runInContext(source, context);
  const c = context.tpbShelf(42);
  c.stagedDiscoveryVolumes=[4];
  const books=[{volume:3,issues:[{series_id:42,number:"19"}]},
    {volume:4,issues:[{series_id:42,number:"19"}]}];
  assert.match(c.discoveryDraftConflicts(books)[0],/TPB 3 and TPB 4/);
  books[0].issues[0].number="18";
  assert.equal(c.discoveryDraftConflicts(books).length,0);
});

test("only distinct confirmed series IDs earn the Multi-series label", () => {
  const context=vm.createContext({});
  vm.runInContext(source,context);
  const main=[1,2,3,4,5].map(n=>({series_id:42,series:"Superman",number:n}));
  assert.equal(context.tpbIssueRange(main,42).short,"#1–5");
  assert.equal(context.tpbIssueRange([...main,{series_id:null,number:1}],42).short,"Pending catalogue");
  assert.equal(context.tpbIssueRange([{series_id:90,series:"Annual",number:1}],42).short,"Annual");
  assert.equal(context.tpbIssueRange([...main,{series_id:90,series:"Annual",number:1}],42).short,"Multi-series");
});

test("partial discovery shows progress and does not lock issue editing",()=>{
  const context=vm.createContext({});
  vm.runInContext(source,context);
  const c=context.tpbShelf(42);
  c.editorReady=true;
  c.shelf.discovery={phase:"running",progress:{checked:26,isbns:51}};
  assert.match(c.activeSummary,/26\/51/);
  assert.equal(c.editorLocked,false);
  c.shelf.discovery={phase:"partial",diagnostics:["Secondary source unavailable"]};
  assert.equal(c.attentionSummary,"");
  const future={rows:[{series_id:42,issue_id:null}],blockers:["Issue #45: not yet catalogued or mapping needs review."],cover:{},build:{}};
  assert.deepEqual(Array.from(context.tpbCardWarnings(future,{})),[]);
});

test("standalone collections use persistent IDs for navigation, editing and actions", async () => {
  const t=detailNavigation(), c=t.component;
  const books=["One","Two"].map((title,i)=>({title,volume:null,book_id:175123456789001+i,issues:[]}));
  c.shelf.books=books;
  c.groups=books.map(b=>({...b,cover:{thumb:"cover.jpg"},build:{},eligible:true}));
  const second=c.groups[1], key=second.book_id;
  c.actions(second);
  assert.equal(c.group.title,"Two");
  assert.equal(c.caption(second),"Two");
  assert.equal(t.location.hash,"#tpb-"+key);
  assert.match(c.media(second,"thumb"),new RegExp("/file/"+key+"/thumb"));
  c.edit(key);
  assert.equal(c.book.title,"Two");
  c.closeEditor();
  const calls=[];
  t.context.tpbRequest=async(path,method,data)=>{calls.push(data);return {queued:1};};
  await c.assembleVolume(key);
  assert.equal(calls[0].volume,key);
  assert.equal(c.notice,"Two queued for assembly.");
  await c.execute("find",second);
  assert.equal(calls[1].volume,key);
  c.destroy();
});

test("manual ISBN contents insert between books without renumbering", () => {
  const context=vm.createContext({});
  vm.runInContext(source,context);
  const c=context.tpbShelf(42);
  const before={volume:2,title:"Before",issues:[{series_id:42,number:"6"}]};
  const after={volume:3,title:"After",issues:[{series_id:42,number:"16"}]};
  c.shelf={revision:7,books:[before,after],items:{}};
  c.editorPage="boundaries"; c.editorScrollTop=()=>{};
  c.resetEditorDraft();
  c.addBook(); c.book.isbn="9781779527561";
  c.isbnLookup={isbn:c.book.isbn,options:[]};
  c.useISBNContents({book:{volume:null,book_id:1234567,title:"Event",isbn:c.book.isbn,
    issues:[{series_id:99,number:"1064"},{series_id:42,number:"13"}],evidence:"ISBN source"}});
  assert.deepEqual(Array.from(c.draft,b=>b.title),["Before","Event","After"]);
  assert.deepEqual(Array.from(c.draft,b=>b.volume),[2,null,3]);
  c.moveBook(1,0);
  assert.deepEqual(Array.from(c.draft,b=>b.title),["Event","Before","After"]);
  assert.equal(c.draft[0].book_id,1234567);
  assert.equal(c.shelf.books.length,2);
});

test("ISBN, file import and mobile order controls are direct editor actions",()=>{
  for(const action of ["findBoundaryISBN()","useISBNContents(option)","loadJSONFile($event)",
      "moveBook(i,i-1)","moveBook(i,i+1)","rejectDiscoveryProposal(proposal)"])
    assert.ok(editorTemplate.includes(action),action);
});


test("Remove TPB changes only the draft without a native dialog and can be undone",()=>{
  const t=detailNavigation(), c=t.component;
  t.context.confirm=()=>{throw Error("draft removal must not use a native confirmation")};
  c.edit();c.openBook(0);
  const original=JSON.stringify(c.shelf.books);
  const n=c.draft.length;
  c.removeBook();
  assert.equal(c.draft.length,n-1);
  assert.equal(c.editorPanel,"list");
  assert.equal(JSON.stringify(c.shelf.books),original);
  assert.ok(c.editorDirty);
  c.undoRemoveBook();
  assert.equal(JSON.stringify(c.draft),original);
  assert.equal(c.editorDirty,false);
  c.destroy();
});

test("local issue choices show ownership and require explicit identity when ambiguous",()=>{
  const t=detailNavigation(), c=t.component;
  c.shelf.books[0].issues=[{issue_id:11},{series_name:"Action Comics",number:"1"},{issue_id:12}];
  c.edit();c.openBook(0);
  c.draftLocalItems={
    61:{issue_id:61,comicvine_id:601,series_id:3,series:"Action Comics",series_year:1938,number:"1",kind:"issue",owned:false,external_candidates:["action comics"]},
    62:{issue_id:62,comicvine_id:602,series_id:4,series:"Action Comics",series_year:2016,number:"1",kind:"issue",owned:true,external_candidates:["action comics"]},
  };
  assert.deepEqual(Array.from(c.localChoices(c.book.issues[1]),x=>x.issue_id),[62,61]);
  assert.match(c.localChoiceLabel(c.editorItems[62]),/2016.*Owned/);
  assert.equal(c.book.issues[1].series_name,"Action Comics");
  c.assignLocalIssue(1,62);
  assert.equal(c.book.issues[1].issue_id,62);
  assert.equal(c.refOwnership(c.book.issues[1]),"Owned");
  assert.equal(c.shelf.books[0].issues[1].series_name,"Action Comics");
  c.destroy();
});

test("exact ISBN matches keep local external ownership details in the draft",()=>{
  const t=detailNavigation(), c=t.component;
  c.edit();c.addBook();c.book.isbn="9781779527561";
  c.isbnLookup={isbn:c.book.isbn,options:[]};
  c.useISBNContents({book:{volume:null,book_id:1234567,title:"Event",isbn:c.book.isbn,
    issues:[{issue_id:71,series_id:3,number:"1064"}],evidence:"ISBN source"},
    items:{71:{issue_id:71,series_id:3,series:"Action Comics",number:"1064",kind:"issue",owned:true}}});
  assert.match(c.refLabel(c.book.issues[0]),/Action Comics #1064/);
  assert.equal(c.refOwnership(c.book.issues[0]),"Owned");
  c.destroy();
});
