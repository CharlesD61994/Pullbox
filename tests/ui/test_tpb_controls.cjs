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
    vm.runInNewContext(expression, { group, actionBusy });
}

test("individual Assemble is explicitly enabled when the build has no queue record", () => {
  const disabled = disabledBinding("assembleVolume()");
  assert.equal(disabled({ eligible: true, build: {} }), false);
  assert.equal(disabled({ eligible: true, build: { queued: false } }), false);
  assert.equal(disabled({ eligible: true, build: { file: "existing.cbz" } }), false);
  assert.equal(disabled({ eligible: true, build: { queued: true } }), true);
  assert.equal(disabled({ eligible: false, build: {} }), true);
  assert.equal(disabled({ eligible: true, build: {} }, true), true);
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
  component.current = 2;
  component.reload = async () => {};
  await component.assembleVolume();
  assert.deepEqual(calls, [{
    path: "42/actions", method: "POST", action: "assemble", revision: 7,
    volume: 2, url: "", file: "",
  }]);
  assert.equal(component.notice, "TPB 2 queued for assembly.");
  assert.equal(component.actionBusy, false);

  component.groups[1].build.queued = true;
  await component.assembleVolume();
  assert.equal(calls.length, 1);
  assert.match(component.error, /not eligible/);
});
