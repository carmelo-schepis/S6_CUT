import { useEffect, useState } from "react";
import { Download, Wifi, WifiOff } from "lucide-react";
import { Button, Message } from "./common";
import { activateWaitingServiceWorker, PWA_UPDATE_READY_EVENT } from "../pwa";

export function PwaStatus() {
  const [online, setOnline] = useState(() => typeof navigator === "undefined" || navigator.onLine);
  const [backOnline, setBackOnline] = useState(false);
  const [updateRegistration, setUpdateRegistration] = useState<ServiceWorkerRegistration | null>(null);
  const [applyingUpdate, setApplyingUpdate] = useState(false);

  useEffect(() => {
    let recoveryTimer = 0;
    const handleOffline = () => {
      window.clearTimeout(recoveryTimer);
      setOnline(false);
      setBackOnline(false);
    };
    const handleOnline = () => {
      window.clearTimeout(recoveryTimer);
      setOnline(true);
      setBackOnline(true);
      recoveryTimer = window.setTimeout(() => setBackOnline(false), 4_000);
    };
    window.addEventListener("offline", handleOffline);
    window.addEventListener("online", handleOnline);
    return () => {
      window.clearTimeout(recoveryTimer);
      window.removeEventListener("offline", handleOffline);
      window.removeEventListener("online", handleOnline);
    };
  }, []);

  useEffect(() => {
    const handleUpdateReady = (event: Event) => {
      const registration = (event as CustomEvent<ServiceWorkerRegistration>).detail;
      if (registration?.waiting) setUpdateRegistration(registration);
    };
    window.addEventListener(PWA_UPDATE_READY_EVENT, handleUpdateReady);
    return () => window.removeEventListener(PWA_UPDATE_READY_EVENT, handleUpdateReady);
  }, []);

  const update = () => {
    if (!updateRegistration || !activateWaitingServiceWorker(updateRegistration)) return;
    setApplyingUpdate(true);
  };

  return <>
    {!online && <Message tone="warning" className="message-page pwa-status-offline" data-testid="pwa-offline-status" icon={<WifiOff aria-hidden="true" />}>
      Offline mode — the loaded app shell remains available.
    </Message>}
    {online && backOnline && <Message tone="success" className="message-page pwa-status-online" data-testid="pwa-online-status" icon={<Wifi aria-hidden="true" />}>
      Back online — local engine requests can resume.
    </Message>}
    {updateRegistration && <Message tone="info" className="message-page pwa-status-update" data-testid="pwa-update-status" icon={<Download aria-hidden="true" />}
      actions={<Button onClick={update} disabled={applyingUpdate}>{applyingUpdate ? "Applying update…" : "Update app"}</Button>}>
      A new S6_cut version is ready.
    </Message>}
  </>;
}
