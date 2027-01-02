import { registerActions } from "./actions.js";
import { setProposalRefresh } from "./agentic_proposals.js";
import { onRefreshRequired, reloadPage } from "./api.js";
import { initAssistant, refreshResources } from "./assistant_chat.js";
import { initAudioPlayer } from "./audio_transport.js";
import {
  closeSidebarPortrait,
  goHome,
  initAutoscroll,
  initChatKeyNav,
  initChatSwipeNav,
  initWorkflowMutationListener,
  loadConversations,
  loadWorkflowManifest,
  refreshConversationMessages,
  renderMessages,
  toggleInspector,
} from "./chat.js";
import { initComposer, renderComposerControls } from "./chat_composer.js";
import { inspectMessage } from "./chat_inspector.js";
import { initDocumentMode, leaveDocumentMode, loadDocuments } from "./document.js";
import { renderDocAuditPane } from "./document_audit.js";
import { handleExpressionPlaybackKey } from "./expression_playback.js";
import { initGroupSetup } from "./group_setup.js";
import { openImageLightbox } from "./image_lightbox.js";
import { loadInteractiveFragments, loadMoodFragments } from "./library.js";
// Imported for the actions it registers.
import "./library_browser.js";
import { loadCharacters } from "./library_sidebar.js";
import { initWorldProposalActions, loadWorlds, setWorldProposalRefresh } from "./lorebooks.js";
import { initMessageHtmlActions } from "./message_html.js";
import { closeSidebarDrawer, initMobileUi } from "./mobile.js";
import { isUtilityPanelOpen, restoreUtilityPanel } from "./panels.js";
// Imported for the actions it registers.
import "./backups.js";
import { loadProfiles } from "./profiles.js";
import { loadPromptLayout } from "./prompt_layout.js";
import { initTheme, initThemeList, loadSettings, renderToolsPanel } from "./settings.js";
import {
  closeFlyout,
  initFlyouts,
  openFlyout,
  restoreSections,
  toggleFlyout,
  toggleSection,
} from "./sidebar_sections.js";
// Imported for the actions it registers.
import "./slop_score.js";
import { S } from "./state.js";
import { initTabLock } from "./tabLock.js";
import { initUiSizing, localPx } from "./ui_sizing.js";
import { $, fromMessageBody, initImageFallbacks } from "./utils.js";
import { loadWorkflowModules, preloadWorkflowModules } from "./workflow_loader.js";
import { initWorkflowTextInteraction } from "./workflow_text_interaction.js";

const LS_SIDEBAR_COLLAPSED = "orb-sidebar-collapsed";

// Sidebar sections collapse from their header. A collapsed header that was
// pinned at the top scrolls back into view so its old offset does not hide it.
function initSidebarSections() {
  const scroller = document.querySelector("#sidebar .sidebar-scroll");
  if (!scroller) return;
  const markStuck = () => {
    const top = scroller.getBoundingClientRect().top;
    for (const header of scroller.querySelectorAll(".sidebar-section-header")) {
      const section = header.parentElement.getBoundingClientRect();
      header.classList.toggle("stuck", section.top < top && section.bottom > top);
    }
  };
  scroller.addEventListener("scroll", markStuck, { passive: true });
  registerActions("sidebar", {
    toggleSection: (header) => {
      if (toggleSection(header)) {
        const overshoot = localPx(scroller, scroller.getBoundingClientRect().top - header.getBoundingClientRect().top);
        if (overshoot > 0) scroller.scrollTop -= overshoot;
      }
      markStuck();
    },
    toggleFlyout: (header) => toggleFlyout(header),
    closeFlyout: () => closeFlyout(),
    toggleCollapsed: () => {
      const app = $("app");
      app.classList.add("sidebar-toggled");
      setSidebarCollapsed(!app.classList.contains("sidebar-collapsed"));
    },
  });
  restoreSections(scroller);
  initFlyouts();
  setSidebarCollapsed(localStorage.getItem(LS_SIDEBAR_COLLAPSED) === "1");
}

function setSidebarCollapsed(collapsed) {
  if (collapsed) closeFlyout();
  $("app").classList.toggle("sidebar-collapsed", collapsed);
  localStorage.setItem(LS_SIDEBAR_COLLAPSED, collapsed ? "1" : "0");
}

function toggleBurger() {
  $("burger-dropdown").classList.toggle("open");
}
function closeBurger() {
  $("burger-dropdown").classList.remove("open");
}

// The app title leads home: the chat view with no chat open, from Document mode too.
registerActions("app", {
  home: () => {
    if (!leaveDocumentMode()) return;
    goHome();
    closeSidebarDrawer();
  },
});

registerActions("menu", { toggleBurger: () => toggleBurger() });

// Clicking outside the menu closes it, and so does picking one of its items.
document.addEventListener("click", (e) => {
  if (e.target.closest("#burger-btn")) return;
  if (!e.target.closest("#burger-dropdown") || e.target.closest(".burger-menu-item")) closeBurger();
});

document.addEventListener("click", (e) => {
  const item = e.target.closest("[data-chat-action]");
  if (!item || fromMessageBody(item)) return;
  if (item.dataset.chatAction === "inspector") toggleInspector();
  else document.dispatchEvent(new CustomEvent(`${item.dataset.chatAction}-request`));
});

document.addEventListener("click", (e) => {
  const src = e.target.closest(".workflow-artifact-image");
  if (src) openImageLightbox(src.src, src.alt);
});

initImageFallbacks();
initTheme();
initUiSizing();
initThemeList();
initMessageHtmlActions();
initComposer();
initChatKeyNav();
document.addEventListener("keydown", handleExpressionPlaybackKey);
initAutoscroll();
initChatSwipeNav();
initWorkflowTextInteraction();
initAudioPlayer();
initTabLock();
initWorkflowMutationListener();
initGroupSetup();
initSidebarSections();
initAssistant();

if (!S.activeConvId) {
  renderMessages();
}

/** Run one startup load, logging a failure without stopping the others. */
async function startupStep(what, load) {
  try {
    await load();
  } catch (e) {
    console.error(`Failed to ${what}:`, e);
  }
}

async function initAll() {
  initMobileUi({ closeBurger, closeSidebarPortrait });
  setWorldProposalRefresh(refreshConversationMessages);
  initWorldProposalActions();
  setProposalRefresh(async (resources) => {
    await Promise.all([refreshResources(resources), refreshConversationMessages()]);
    if (S.inspectedMsgId != null) await inspectMessage(S.inspectedMsgId);
  });
  initDocumentMode();
  // Each panel's owner fills it as its data loads; the document pane waits for settings below.
  restoreUtilityPanel("tools-panel");
  restoreUtilityPanel("inspector");

  // Load independent lanes concurrently, preserving order within each lane.
  const manifest = startupStep("load workflow manifest", loadWorkflowManifest).then(preloadWorkflowModules);
  const settings = startupStep("load settings", loadSettings);
  settings.then(() => S.documentMode && isUtilityPanelOpen("tools-panel") && renderDocAuditPane());
  await Promise.all([
    // Conversations first: loadCharacters fetches the (large) conversation list
    // itself when S.conversations is not set yet.
    startupStep("load conversations", loadConversations).then(() => startupStep("load characters", loadCharacters)),
    startupStep("load worlds", loadWorlds),
    startupStep("load profiles", loadProfiles),
    // These render against state loadSettings fills in (the Agent switch and
    // enabled tools gate the fragment lists), so they wait for it.
    settings.then(() =>
      Promise.all([
        startupStep("load interactive fragments", loadInteractiveFragments),
        startupStep("load mood fragments", async () => {
          try {
            await loadMoodFragments();
          } catch (e) {
            $("frag-list").innerHTML =
              '<div style="color:var(--text-muted);font-size:var(--fs-sm);padding:4px 0;">Failed to load mood fragments</div>';
            throw e;
          }
        }),
        startupStep("load prompt layout", loadPromptLayout),
        startupStep("load documents", loadDocuments),
        // Workflow modules register UI in the order they evaluate, so they still evaluate one at a time in manifest
        // order; the preload above has their entry files in flight already.
        manifest.then(() =>
          startupStep("load workflow modules", async () => {
            // Plug-ins register Tools panel cards as they evaluate.
            if (await loadWorkflowModules()) renderToolsPanel();
            renderComposerControls();
          }),
        ),
      ]),
    ),
  ]);
  // A first run has nowhere to send a turn: start where that is set up.
  if (!S.settings?.endpoint_url?.trim()) openFlyout("endpoints-section");
}

initAll();

onRefreshRequired(() => {
  const input = document.getElementById("chat-input");
  if (input && S.activeConvId) localStorage.setItem(`orb-chat-draft:${S.activeConvId}`, input.value);
  // The reload fires the real beforeunload, which flushes document drafts.
  reloadPage();
});
