import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import { carriesFiles, readDrop, sendFile, uploadProblem } from "../web/files.mjs";

const markup = await readFile(new URL("../web/index.html", import.meta.url), "utf8");
const source = await readFile(new URL("../web/files.mjs", import.meta.url), "utf8");

class FakeRequest {
  upload = {};
  headers = {};
  open(...call) { this.call = call; }
  setRequestHeader(name, value) { this.headers[name] = value; }
  send(body) { this.body = body; }
  abort() { this.onabort(); }
  answer(status, body) { Object.assign(this, { status, responseText: body }).onload(); }
}

const start = (name = "a.txt") => {
  const request = new FakeRequest();
  const steps = [];
  const file = { name, size: 10 };
  const upload = sendFile(file, { token: "pw", request, onProgress: (...step) => steps.push(step) });
  return { request, steps, file, ...upload };
};

test("a file goes out with its name encoded, and reports progress", async () => {
  const { request, steps, file, done } = start("ça 你好.txt");
  assert.deepEqual(request.call, ["POST", "/api/v1/files/upload"]);
  assert.equal(request.headers["X-File-Name"], encodeURIComponent("ça 你好.txt"));
  assert.equal(request.headers["X-Human-Control-Token"], "pw");
  assert.equal(request.body, file);
  request.upload.onprogress({ loaded: 4 });
  assert.deepEqual(steps, [[4, 10]]);
  request.answer(201, '{"path":"/home/desktop/Downloads/a.txt"}');
  assert.equal((await done).path, "/home/desktop/Downloads/a.txt");
});

test("each failure has its own words", async () => {
  const words = async (act) => {
    const upload = start();
    act(upload.request);
    return upload.done.then(() => assert.fail(), uploadProblem);
  };
  assert.match(await words((request) => request.onerror()), /connection was lost/);
  assert.match(await words((request) => request.answer(413, "<html>")), /^Too large\.$/);
  assert.match(
    await words((request) => request.answer(413, '{"error":{"message":"the limit is 5 MiB"}}')),
    /the limit is 5 MiB/,
  );
  assert.match(await words((request) => request.answer(507, "{}")), /disk space/);
  assert.match(await words((request) => request.answer(502, "")), /^Not saved\.$/);
});

test("cancel ends the request and is not a failure", async () => {
  const { done, cancel } = start();
  cancel();
  await assert.rejects(done, (error) => error.canceled);
});

test("a drop tells folders from files, and text is not a file", () => {
  const item = (name, isDirectory) => ({ webkitGetAsEntry: () => ({ name, isDirectory }) });
  const drop = readDrop({
    files: [{ name: "a.txt" }, { name: "photos" }],
    items: [item("a.txt", false), item("photos", true)],
  });
  assert.deepEqual(drop, { files: [{ name: "a.txt" }], folders: ["photos"] });
  assert.equal(carriesFiles({ dataTransfer: { types: ["text/plain"] } }), false);
  assert.equal(carriesFiles({ dataTransfer: { types: ["Files"] } }), true);
});

test("the page has the parts the script needs, and names never become markup", () => {
  for (const id of source.matchAll(/querySelector\("#([a-z-]+)"\)/g)) {
    assert.match(markup, new RegExp(`id="${id[1]}"`), id[1]);
  }
  assert.doesNotMatch(source, /innerHTML|insertAdjacentHTML/);
});
