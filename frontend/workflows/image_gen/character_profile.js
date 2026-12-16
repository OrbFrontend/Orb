import {
  api,
  convUrl,
  esc,
  escAttr,
  getActiveConvId,
  getGroupCast,
  registerAction,
  toast,
} from "/static/workflow_api.js";

const WORKFLOW_ID = "image_gen";

// Mirrors MAX_REFERENCE_IMAGES, MAX_REFERENCE_IMAGE_B64 and MAX_REFERENCE_IMAGES_B64 in backend/workflows/image_gen/config.py.
const MAX_REFERENCE_IMAGES = 6;
const MAX_REFERENCE_IMAGE_BYTES = 10_000_000;
const MAX_REFERENCE_TOTAL_BYTES = 30_000_000;
const REFERENCE_CAPTION_CHARS = 200;
const REFERENCE_IMAGE_MIMES = ["image/png", "image/jpeg", "image/webp"];

// Each `{id, caption, image_b64, mime}`, the default first.
let referenceImages = [];
let loadedProfile = null;
let memberId = null;

export function initCharacterProfile() {
  registerAction(WORKFLOW_ID, "referenceFile", (el) => addReferenceImages(el));
  registerAction(WORKFLOW_ID, "referenceRemove", (el) => {
    referenceImages = referenceImages.filter((image) => image.id !== el.dataset.refId);
    renderReferenceImages();
  });
  registerAction(WORKFLOW_ID, "referenceDefault", (el) => {
    const picked = referenceImages.find((image) => image.id === el.dataset.refId);
    if (!picked) return;
    referenceImages = [picked, ...referenceImages.filter((image) => image !== picked)];
    renderReferenceImages();
  });
  registerAction(WORKFLOW_ID, "referenceCaption", (el) => {
    const image = referenceImages.find((entry) => entry.id === el.dataset.refId);
    if (image) image.caption = el.value;
  });
  registerAction(WORKFLOW_ID, "profileMember", (el) => selectMember(el));
}

export function resetCharacterProfile() {
  referenceImages = [];
  loadedProfile = null;
  memberId = null;
}

// getRandomValues rather than randomUUID: the latter exists only in a secure context, and Orb is often served over plain http.
function newImageId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(6)), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

function storedImages(profile) {
  return (Array.isArray(profile?.reference_images) ? profile.reference_images : []).map((image) => ({
    id: image.id,
    caption: image.caption || "",
    image_b64: image.image_b64,
    mime: image.mime,
  }));
}

function castWithCards() {
  return (getGroupCast() || []).filter((member) => member.card_id);
}

function profileTarget() {
  return memberId ? { speaker_member_id: memberId } : {};
}

function currentProfile() {
  return {
    appearance_prompt: document.getElementById("ig-appearance")?.value || "",
    negative_prompt: document.getElementById("ig-profile-negative")?.value || "",
    reference_images: referenceImages.map((image) => ({ ...image })),
  };
}

export function profileIsDirty() {
  if (!loadedProfile || !document.getElementById("ig-appearance")) return false;
  return JSON.stringify(currentProfile()) !== JSON.stringify(loadedProfile);
}

function selectMember(select) {
  const next = select.value;
  if (next === memberId) return;
  if (profileIsDirty() && !window.confirm("Discard your unsaved changes for this character?")) {
    select.value = memberId;
    return;
  }
  memberId = next;
  populateProfile();
}

function memberPickerHtml(cast) {
  if (!cast.length) return "";
  const options = cast
    .map(
      (member) =>
        `<option value="${escAttr(member.id)}"${member.id === memberId ? " selected" : ""}>${esc(member.name)}</option>`,
    )
    .join("");
  return `<label class="ig-profile-member">Cast member
      <select id="ig-profile-member" data-wf-action="image_gen:profileMember" data-wf-on="change">${options}</select>
    </label>
    <span class="image-gen-note">Each character in the scene has its own appearance, negative prompt, and reference image.</span>`;
}

function referenceItemHtml(image, index) {
  const id = escAttr(image.id);
  return `<li class="ig-reference-item">
      <img class="ig-reference-thumb" alt="${escAttr(image.caption || "Character reference image")}" src="data:${escAttr(image.mime || "image/png")};base64,${escAttr(image.image_b64)}">
      <div class="ig-reference-controls">
        <input type="text" class="ig-reference-caption" maxlength="${REFERENCE_CAPTION_CHARS}" value="${escAttr(image.caption)}"
          placeholder="Caption, e.g. front view, full body" aria-label="Caption"
          data-wf-action="image_gen:referenceCaption" data-wf-on="input" data-ref-id="${id}">
        <div class="ig-reference-actions">
          ${
            index === 0
              ? `<span class="image-gen-note">Default</span>`
              : `<button class="btn btn-sm" data-wf-action="image_gen:referenceDefault" data-ref-id="${id}">Make default</button>`
          }
          <button class="btn btn-sm" data-wf-action="image_gen:referenceRemove" data-ref-id="${id}">Remove</button>
        </div>
      </div>
    </li>`;
}

function referenceImageHtml() {
  const items = referenceImages.map(referenceItemHtml).join("");
  const full = referenceImages.length >= MAX_REFERENCE_IMAGES;
  return `${items ? `<ul class="ig-reference-list">${items}</ul>` : ""}
    <div class="ig-reference-add">
      ${full ? "" : `<input type="file" multiple accept="image/png,image/jpeg,image/webp" data-wf-action="image_gen:referenceFile" data-wf-on="change">`}
      ${
        items
          ? ""
          : `<span class="image-gen-note ig-reference-empty">No reference image — the character card's avatar is used.</span>`
      }
    </div>`;
}

function renderReferenceImages() {
  const host = document.getElementById("ig-reference-host");
  if (host) host.innerHTML = referenceImageHtml();
}

function storedBytes() {
  return referenceImages.reduce((total, image) => total + Math.floor((image.image_b64.length * 3) / 4), 0);
}

async function readImage(file) {
  const bytes = new Uint8Array(await file.arrayBuffer());
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(binary);
}

async function addReferenceImages(input) {
  const files = Array.from(input.files || []);
  input.value = "";
  for (const file of files) {
    if (referenceImages.length >= MAX_REFERENCE_IMAGES) {
      toast(`A character holds up to ${MAX_REFERENCE_IMAGES} reference images`, "error");
      break;
    }
    if (!REFERENCE_IMAGE_MIMES.includes((file.type || "").toLowerCase())) {
      toast(`${file.name}: Orb accepts PNG, JPEG and WebP reference images`, "error");
      continue;
    }
    if (file.size > MAX_REFERENCE_IMAGE_BYTES) {
      toast(`${file.name} is too large — use one under 10 MB`, "error");
      continue;
    }
    if (storedBytes() + file.size > MAX_REFERENCE_TOTAL_BYTES) {
      toast(`${file.name} would take this character's images past 30 MB together`, "error");
      continue;
    }
    try {
      referenceImages.push({
        id: newImageId(),
        caption: "",
        image_b64: await readImage(file),
        mime: file.type.toLowerCase(),
      });
    } catch {
      toast(`Could not read ${file.name}`, "error");
    }
  }
  renderReferenceImages();
}

export async function populateProfile() {
  const el = document.getElementById("ig-profile");
  if (!el || !getActiveConvId()) return;
  const cast = getGroupCast() ? castWithCards() : null;
  if (cast) {
    if (!cast.length) {
      el.textContent = "This scene has no character cards to describe.";
      return;
    }
    if (!cast.some((member) => member.id === memberId)) memberId = cast[0].id;
  } else {
    memberId = null;
  }
  try {
    const res = await api.post(convUrl(getActiveConvId(), "workflows", WORKFLOW_ID, "trigger"), {
      action: "get_profile",
      ...profileTarget(),
    });
    if (!res?.profile) {
      el.textContent = "This conversation has no character.";
      return;
    }
    el.classList.remove("image-gen-note");
    referenceImages = storedImages(res.profile);
    el.innerHTML = `<div class="ig-profile-fields">
        ${cast ? memberPickerHtml(cast) : ""}
        <label>Positive prompt<textarea id="ig-appearance" placeholder="Permanent tags, fill with permanent traits (e.g. long silver hair, black and white). {{char}} means this character.">${esc(res.profile.appearance_prompt || "")}</textarea></label>
        <label>Negative prompt<textarea id="ig-profile-negative" placeholder="Describe what to avoid (e.g. 3D, color). Quality and scene-specific negatives are handled automatically.">${esc(res.profile.negative_prompt || "")}</textarea></label>
        <div class="ig-profile-reference">
          <span class="ig-profile-reference-label">Reference images</span>
          <span class="image-gen-note">Used by workflows with reference image slots. Add separate views, such as back or full body, and caption each one: the prompter sends another view only when its caption matches what a shot needs, and the default otherwise, so make the default the image the model draws this character best from.</span>
          <div id="ig-reference-host">${referenceImageHtml()}</div>
        </div>
      </div>`;
    loadedProfile = currentProfile();
  } catch {
    el.textContent = "Could not load character appearance.";
  }
}

export async function saveProfile() {
  const appearanceEl = document.getElementById("ig-appearance");
  if (!appearanceEl || !getActiveConvId()) return;
  const res = await api.post(convUrl(getActiveConvId(), "workflows", WORKFLOW_ID, "trigger"), {
    action: "set_profile",
    profile: currentProfile(),
    ...profileTarget(),
  });
  if (res?.warning) {
    toast(res.warning, "error");
    referenceImages = storedImages(res.profile);
  }
}
