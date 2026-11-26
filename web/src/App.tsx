import { For, Match, Show, Switch, onSettled } from "solid-js";
import { ChatPane } from "./components/ChatPane.tsx";
import { FlashModal, FlashView } from "./components/FlashModal.tsx";
import { HomeDashboard } from "./components/HomeDashboard.tsx";
import { NavRail } from "./components/NavRail.tsx";
import { NodesView } from "./components/NodesView.tsx";
import { PairingModal } from "./components/PairingModal.tsx";
import { RfDrawer } from "./components/RfDrawer.tsx";
import { TokenPrompt } from "./components/TokenPrompt.tsx";
import { TopBar } from "./components/TopBar.tsx";
import { StationContext, createStationStore } from "./store.ts";

function AppShell() {
  const station = createStationStore();

  onSettled(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        if (station.pairingOpen()) {
          station.setPairingOpen(false);
        } else if (station.flashOpen()) {
          station.setFlashOpen(false);
        }
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  });

  return (
    <StationContext value={station}>
      <div class={["mui-app", { "no-auth": !station.hasToken() }]}>
        <Show when={station.hasToken()}>
          <NavRail />
        </Show>

        <div class="mui-main-col">
          <TopBar />

          <main class="mui-stage">
            <Show when={station.hasToken()} fallback={<TokenPrompt />}>
              <Switch>
                <Match when={station.activeView() === "home"}>
                  <HomeDashboard />
                </Match>
                <Match when={station.activeView() === "chat"}>
                  <ChatPane />
                </Match>
                <Match when={station.activeView() === "nodes"}>
                  <NodesView />
                </Match>
                <Match when={station.activeView() === "radio"}>
                  <RfDrawer />
                </Match>
                <Match when={station.activeView() === "flash"}>
                  <FlashView />
                </Match>
              </Switch>
            </Show>
          </main>
        </div>

        <PairingModal />
        <FlashModal />

        <Show when={station.data.toasts.length > 0}>
          <div class="toast-stack" aria-live="polite">
            <For each={station.data.toasts}>
              {(toast) => (
                <div class={["toast", `tone-${toast.tone}`]}>
                  <div>
                    <div class="toast-title">{toast.title}</div>
                    <Show when={toast.detail}>
                      <div class="toast-detail">{toast.detail}</div>
                    </Show>
                  </div>
                  <button
                    type="button"
                    class="btn btn-xs"
                    onClick={() => station.dismissToast(toast.id)}
                    aria-label="Dismiss notification"
                  >
                    Dismiss
                  </button>
                </div>
              )}
            </For>
          </div>
        </Show>
      </div>
    </StationContext>
  );
}

export function App() {
  return <AppShell />;
}
