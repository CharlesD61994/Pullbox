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
  const direct = disabledBinding("assembleVolume(g.volume)");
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
