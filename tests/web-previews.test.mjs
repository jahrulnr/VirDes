import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import { isThisComputer, previewAddress } from "../web/previews.mjs";

test("an app keeps the port of the page and gets its own host name", () => {
  assert.equal(previewAddress("5173.localhost", new URL("http://127.0.0.1:3000/")), "http://5173.localhost:3000");
  assert.equal(previewAddress("5173.localhost", new URL("http://localhost/")), "http://5173.localhost");
});

test("previews are offered only on this computer", () => {
  for (const name of ["localhost", "virdes.localhost", "127.0.0.1", "[::1]"]) assert.ok(isThisComputer(name), name);
  for (const name of ["192.168.1.4", "virdes.example", "localhost.example", "notlocalhost"]) {
    assert.ok(!isThisComputer(name), name);
  }
});

test("nginx serves an app address apart from the VirDes page", async () => {
  const config = await readFile(new URL("../desktop/config/nginx.conf", import.meta.url), "utf8");
  const [page, app] = config.split(/server_name "~\^\(\?<preview_port>/);
  assert.match(page, /listen 8080 default_server;/);
  assert.ok(app, "the server for previews is missing");
  assert.match(app, /auth_request \/\.virdes-preview\/check;/);
  assert.doesNotMatch(app, /root |alias |websockify|\/api\//);
});
