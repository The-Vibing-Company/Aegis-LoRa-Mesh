import { Show } from "solid-js";
import { isBoardUnlocked, useStation, type ActiveView } from "../store.ts";
import {
  IconChat,
  IconFlash,
  IconHome,
  IconNodes,
  IconPair,
  IconRadio,
  IconShieldLogo,
} from "./Icons.tsx";

export function NavRail() {
  const station = useStation();

  const items: Array<{
    id: ActiveView;
    label: string;
    icon: () => ReturnType<typeof IconHome>;
    badge?: () => number;
    dot?: () => boolean;
  }> = [
    { id: "home", label: "Home", icon: () => <IconHome size={20} /> },
    {
      id: "chat",
      label: "Messages",
      icon: () => <IconChat size={20} />,
      badge: () => station.totalUnread(),
    },
    {
      id: "nodes",
      label: "Nodes",
      icon: () => <IconNodes size={20} />,
      badge: () => station.activeContacts().length || station.data.boards.length,
    },
    { id: "radio", label: "Radio", icon: () => <IconRadio size={20} /> },
    {
      id: "flash",
      label: "Flash",
      icon: () => <IconFlash size={20} />,
      dot: () => station.data.bootselDevices.length > 0,
    },
  ];

  const unlocked = () => isBoardUnlocked(station.activeStatus());

  return (
    <nav class="mui-nav" aria-label="Primary station navigation">
      <button
        type="button"
        class="mui-nav-brand"
        onClick={() => station.setActiveView("home")}
        title="AEGIS-LoRa Home"
      >
        <IconShieldLogo size={26} />
      </button>

      <div class="mui-nav-items">
        {items.map((item) => {
          const isActive = () => station.activeView() === item.id;
          const badgeVal = () => (item.badge ? item.badge() : 0);
          return (
            <button
              type="button"
              class={["mui-nav-btn", { active: isActive() }]}
              onClick={() => {
                if (item.id === "flash") {
                  void station.refreshFlashStatus();
                }
                station.setActiveView(item.id);
              }}
              aria-current={isActive() ? "page" : undefined}
            >
              <span class="mui-nav-icon">
                {item.icon()}
                <Show when={item.id === "chat" && badgeVal() > 0}>
                  <span class="mui-nav-badge">{badgeVal()}</span>
                </Show>
                <Show when={item.dot && item.dot()}>
                  <span class="mui-nav-dot" />
                </Show>
              </span>
              <span class="mui-nav-label">{item.label}</span>
            </button>
          );
        })}
      </div>

      <div class="mui-nav-footer">
        <Show when={unlocked()}>
          <button
            type="button"
            class="mui-nav-btn"
            onClick={() => station.setPairingOpen(true)}
            title="Pair new PQ contact"
          >
            <span class="mui-nav-icon">
              <IconPair size={19} />
            </span>
            <span class="mui-nav-label">Pair</span>
          </button>
        </Show>
      </div>
    </nav>
  );
}
