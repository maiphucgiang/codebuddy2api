import { useEffect, useState } from "react";
import { ErrorNotice } from "./components";
import { useT } from "./i18n";
import s from "./ui.module.scss";

export type UpdateJob = {
  status: string;
  step: string | null;
  target: string | null;
  message: string | null;
  backup: string | null;
  received: number | null;
  total: number | null;
};

export const UPDATE_STEPS = [
  "download",
  "verify",
  "extract",
  "backup",
  "dependencies",
  "replace",
  "restart",
];
// The download dominates the wall time, so it fills most of the bar.
const DOWNLOAD_SHARE = 70;
const SLOW_RESTART_AFTER = 3 * 60 * 1000;
const RELOAD_DELAY = 1500;

function megabytes(value: number): string {
  return (value / 1024 / 1024).toFixed(1);
}

/** Render progress driven by the page's polling loop; only reload once the new release answers. */
export function UpdateProgress({
  job,
  recovering = false,
  readyVersion = null,
  mismatch = null,
}: {
  job: UpdateJob;
  recovering?: boolean;
  readyVersion?: string | null;
  mismatch?: { current: string; target: string } | null;
}) {
  const t = useT();
  const restarting = job.status === "restarting";
  const waiting = recovering || restarting;
  const [slow, setSlow] = useState(false);
  useEffect(() => {
    setSlow(false);
    if (!waiting) return;
    const timer = setTimeout(() => setSlow(true), SLOW_RESTART_AFTER);
    return () => clearTimeout(timer);
  }, [waiting]);

  useEffect(() => {
    if (!readyVersion) return;
    const timer = setTimeout(() => window.location.reload(), RELOAD_DELAY);
    return () => clearTimeout(timer);
  }, [readyVersion]);

  const ready = readyVersion !== null;
  if (mismatch && !ready && job.status !== "failed" && !recovering) {
    return (
      <ErrorNotice
        message={t("updates.versionMismatch", {
          current: `v${mismatch.current}`,
          target: `v${mismatch.target}`,
        })}
      />
    );
  }
  if (job.status === "failed" && !ready && !recovering)
    return <ErrorNotice message={t("updates.failed", { message: job.message ?? "—" })} />;
  if (!ready && !recovering && job.status !== "running" && !restarting) return null;
  const tag = `v${readyVersion ?? job.target ?? ""}`;
  const stepIndex = restarting
    ? UPDATE_STEPS.length - 1
    : UPDATE_STEPS.indexOf(job.step ?? "download");
  const index = Math.max(0, Math.min(UPDATE_STEPS.length - 1, stepIndex));
  const downloading = !restarting && !ready && index === 0;
  const fraction =
    downloading && job.total
      ? Math.min(1, (job.received ?? 0) / job.total)
      : downloading
        ? null
        : 1;
  const percent = ready
    ? 100
    : downloading
      ? Math.round((fraction ?? 0) * DOWNLOAD_SHARE)
      : Math.round(DOWNLOAD_SHARE + ((100 - DOWNLOAD_SHARE) * index) / UPDATE_STEPS.length);
  const indeterminate = downloading && fraction === null;
  let title: string;
  if (ready) {
    title = t("updates.ready", { tag });
  } else if (recovering) {
    title = t("updates.reconnecting", { tag });
  } else if (restarting) {
    title = t("updates.restarting", { tag });
  } else {
    title = t("updates.stepActive", { step: t(`updates.step.${UPDATE_STEPS[index]}`), tag });
  }
  const received = job.received ?? 0;
  return (
    <section className={s.updateProgress} aria-live="polite">
      <div className={s.progressHead}>
        <strong role="status">{title}</strong>
        {!indeterminate && <span>{percent}%</span>}
      </div>
      <div
        className={s.progressTrack}
        role="progressbar"
        aria-label={title}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={indeterminate ? undefined : percent}
      >
        <span
          className={`${s.progressFill} ${indeterminate ? s.progressIndeterminate : ""} ${ready ? s.progressDone : ""}`}
          style={indeterminate ? undefined : { width: `${percent}%` }}
        />
      </div>
      {downloading && (
        <small className={s.storageSubtle}>
          {job.total
            ? t("updates.downloaded", {
                received: megabytes(received),
                total: megabytes(job.total),
              })
            : t("updates.downloadedUnknown", { received: megabytes(received) })}
        </small>
      )}
      <ol className={s.stepList}>
        {UPDATE_STEPS.map((step, position) => {
          const state =
            ready || position < index ? s.stepDone : position === index ? s.stepCurrent : "";
          return (
            <li key={step} className={state}>
              <span aria-hidden="true" />
              {t(`updates.step.${step}`)}
            </li>
          );
        })}
      </ol>
      {job.backup && (
        <small className={s.storageSubtle}>
          {t("updates.backupCreated", { file: job.backup })}
        </small>
      )}
      <ErrorNotice message={slow ? t("updates.restartTimeout") : null} />
    </section>
  );
}
