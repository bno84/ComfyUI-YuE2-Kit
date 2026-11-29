// Comfy on Civitai downloads the file a node's "models" link names for each
// run, so that file is never in the session's own model lists. ComfyUI warns
// about a model value that is not one of its dropdown entries, so every load
// there reported the template's checkpoint as missing although runs fetch it.
// On Civitai only, a file node's linked files join its dropdown. Elsewhere
// nothing changes: a missing required file keeps ComfyUI's standard warning
// and download offer. Display only: the prompt and server checks are unchanged.
import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";
import { unavailableHost } from "./pack_routes.js";

const FILE_NODES = new Set([
  "bno84.CheckpointFile", "bno84.OptionalLoraFile", "bno84.OptionalAudioEncoderFile", "bno84.OptionalModelLora",
]);

// Files a host such as Civitai must not fetch keep their link in bno84.model's
// "download" instead, so they are not listed here.
export function listLinkedFiles(node) {
  const models = node.properties?.models;
  if (!Array.isArray(models)) return;
  for (const widget of node.widgets ?? []) {
    const values = widget.options?.values;
    if (widget.type !== "combo" || !Array.isArray(values)) continue;
    // Only a selected file: that is the one ComfyUI checks and Civitai fetches.
    const linked = models.find((model) => model?.name && model.name === widget.value);
    // A new array: the list may be shared with other nodes of the same type.
    if (linked && !values.includes(linked.name)) widget.options.values = [...values, linked.name];
  }
}

// "civitai" when Comfy on Civitai answers for the pack's routes, otherwise null.
async function detectHost() {
  try {
    return await unavailableHost(await api.fetchApi("/yue2-kit/resolve", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: "[]",
    })) === "civitai" ? "civitai" : null;
  } catch {
    return null;
  }
}

let host = null;

app.registerExtension({
  name: "bno84.HostedModels",
  // ComfyUI awaits init before it registers node types and loads a workflow,
  // so the host is known before the first missing-model check.
  async init() {
    host = await detectHost();
  },
  beforeRegisterNodeDef(nodeType, nodeData) {
    if (!FILE_NODES.has(nodeData.name)) return;
    // The missing-model check runs after nodes are configured, inside subgraphs too.
    const configure = nodeType.prototype.onConfigure;
    nodeType.prototype.onConfigure = function (...args) {
      const result = configure?.apply(this, args);
      if (host === "civitai") listLinkedFiles(this);
      return result;
    };
  },
});
