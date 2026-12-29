// One request with Node's own HTTPS client, for own_matrix.py: its connection is not Python's.
// Reads {"method","url","headers":[[name,value]],"timeout"} and prints what came back.
import http from "node:http";
import https from "node:https";

let input = "";
for await (const part of process.stdin) input += part;
const ask = JSON.parse(input);
const say = (out) => process.stdout.write(JSON.stringify(out) + "\n");
const module = ask.url.startsWith("https:") ? https : http;
const request = module.request(
  ask.url,
  { method: ask.method, headers: Object.fromEntries(ask.headers), timeout: ask.timeout * 1000 },
  (response) => {
    const parts = [];
    response.on("data", (part) => parts.push(part));
    response.on("end", () =>
      say({
        status: response.statusCode,
        proto: "HTTP/" + response.httpVersion,
        headers: response.headers,
        body: Buffer.concat(parts).subarray(0, 65536).toString("base64"),
      }),
    );
  },
);
request.on("timeout", () => request.destroy(new Error("timeout")));
request.on("error", () => say({ error: "no answer" }));
request.end();
