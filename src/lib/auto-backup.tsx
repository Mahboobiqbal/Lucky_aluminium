import { useEffect } from "react";
import { toast } from "sonner";
import { api, getToken } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { saveFileToDisk } from "@/lib/platform";

export const AUTO_BACKUP_INTERVAL_MS = 24 * 60 * 60 * 1000;
export const AUTO_BACKUP_EVENT = "udyana:auto-backup";
export const DEFAULT_BACKUP_FOLDER = ".lucky-aluminium-backups";

let backupInFlight = false;

export function isAutoBackupEnabled(): boolean {
  return localStorage.getItem("udyana_auto_backup") !== "false";
}

export function getBackupFolder(): string {
  const stored = localStorage.getItem("udyana_backup_folder")?.trim();
  if (!stored || stored === ".udyana-backups") return DEFAULT_BACKUP_FOLDER;
  return stored;
}

export function getLastAutoBackup(): number {
  return Number(localStorage.getItem("udyana_last_auto_backup")) || 0;
}

export function getNextBackupIn(): string {
  const elapsed = Date.now() - getLastAutoBackup();
  const remaining = Math.max(0, AUTO_BACKUP_INTERVAL_MS - elapsed);
  const hrs = Math.floor(remaining / 3_600_000);
  const mins = Math.floor((remaining % 3_600_000) / 60_000);
  return hrs > 0 ? `${hrs}h ${mins}m` : `${mins}m`;
}

function localDateStamp(now = new Date()): string {
  const y = now.getFullYear();
  const m = String(now.getMonth() + 1).padStart(2, "0");
  const d = String(now.getDate()).padStart(2, "0");
  return `${y}-${m}-${d}`;
}

export async function runAutoBackupNow(): Promise<boolean> {
  if (backupInFlight) return false;
  backupInFlight = true;
  try {
    await api.post("/api/backup/snapshot");
    const token = getToken();
    const res = await fetch(`${import.meta.env.VITE_API_URL || "http://localhost:8000"}/api/backup/export`, {
      method: "POST",
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    });
    if (!res.ok) throw new Error(`Export failed (${res.status})`);
    const blob = await res.blob();
    const now = new Date();
    await saveFileToDisk(`backup-${localDateStamp(now)}.json`, blob, getBackupFolder());
    localStorage.setItem("udyana_last_auto_backup", String(now.getTime()));
    localStorage.setItem("udyana_last_auto_backup_label", now.toLocaleString());
    window.dispatchEvent(new CustomEvent(AUTO_BACKUP_EVENT, { detail: { at: now.getTime() } }));
    return true;
  } catch (err) {
    console.error("Auto-backup failed", err);
    toast.error("Auto-backup failed");
    return false;
  } finally {
    backupInFlight = false;
  }
}

export function AutoBackupRunner() {
  const { can, isAuthenticated } = useAuth();
  const allowed = isAuthenticated && can("backup", "create") && can("backup", "export");

  useEffect(() => {
    if (!allowed || !isAutoBackupEnabled()) return;

    const maybeRun = () => {
      if (Date.now() - getLastAutoBackup() >= AUTO_BACKUP_INTERVAL_MS) {
        void runAutoBackupNow();
      }
    };

    maybeRun();
    const id = setInterval(maybeRun, 60_000);
    const onVisible = () => {
      if (document.visibilityState === "visible") maybeRun();
    };
    window.addEventListener("focus", maybeRun);
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      clearInterval(id);
      window.removeEventListener("focus", maybeRun);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [allowed]);

  return null;
}
