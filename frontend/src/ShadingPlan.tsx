import { useEffect, useMemo, useRef, useState } from "react";
import { filmStatesAt, gatePlan } from "./shading";
import type { ShadingResult } from "./shading";
import { CELL_SIZE, filmCellEdges, filmGrid, resolveWindow, timeToMinute, validateShadingTime, validateWindow, walls } from "./model";
import { defaultShadingTime, m2 } from "./model";
import type { ShadingTime, Space } from "./model";
import { DAY_MINUTES, formatMinute, protectedRegions, shadedCells } from "./sunlight";
import type { BlockingSchedule as Schedule } from "./sunlight";
import { applyFilmSchedule, fetchFilmLogs, fetchFilmState, formatTimeLabel, sendFilmCommands, toggleFilmMarkerMode, userMessage } from "./spaceApi";
import type { FilmApplicationLogEntry, ScheduleApplyResponse, WindowFilmStateResponse } from "./spaceApi";
import type { ReactNode } from "react";

// Surface gap between cells, in cell units: white space separates the cells instead of grid lines.
const GAP = 0.14;

// MAR5.3 / WAR4.3: the window as 10 cm film cells, seen from inside; row 0 is the top row.
export function FilmGrid({ space, schedule, hour, marker = false, prediction, setting = defaultShadingTime }: { space: Space; schedule?: Schedule; hour?: number; marker?: boolean; prediction?: ShadingResult; setting?: ShadingTime }) {
  const win = resolveWindow(space);
  if (!win) return null;
  // Older saved windows skip validation on load; don't draw a grid from sizes the form would reject.
  const problem = validateWindow(space);
  if (problem) return <p className="muted small">{problem}</p>;
  const serverWindow = prediction?.plan?.windows[0];
  const { cols, rows } = filmGrid(win, serverWindow && {
    rows: serverWindow.film_rows, cols: serverWindow.film_cols,
  });
  if (prediction && !prediction.plan) {
    const loading = !prediction.error && !prediction.empty;
    return <figure className="film-grid">{loading && <div className="film-grid-skeleton" style={{ aspectRatio: `${cols} / ${rows}` }} aria-hidden="true" />}<p className={prediction.error ? "error" : "muted small"} role={prediction.error ? "alert" : "status"}>{prediction.error ?? (prediction.empty ? "아직 이 공간의 차광 계획이 없습니다." : "차광 계획을 계산하는 중…")}</p></figure>;
  }
  if (serverWindow && (serverWindow.film_cols !== cols || serverWindow.film_rows !== rows))
    return <p className="error" role="alert">저장된 창문 규격과 차광 계획이 달라요. 최신 공간 정보를 불러와 주세요.</p>;
  let states: ReturnType<typeof filmStatesAt> | undefined;
  try {
    if (prediction?.plan && hour !== undefined) states = filmStatesAt(prediction.plan, hour, setting, (id) => space.regions.find((r) => r.id === id)?.shadingSchedule);
  } catch {
    return <p className="error" role="alert">선택한 시각의 차광 계획을 확인할 수 없어요. 다시 계산해 주세요.</p>;
  }
  const counts = { infeasible: 0, unknown: 0 };
  for (const cell of states?.values() ?? []) {
    if (cell.state === "infeasible" || cell.state === "unknown") counts[cell.state]++;
  }
  const showShading = hour !== undefined && !!schedule;
  // Nothing is covered: say why, so an empty preview next to a sunlit floor is not read as a mistake.
  let whyEmpty = "";
  if (states && hour !== undefined && prediction?.plan && ![...states.values()].some((c) => c.state === "opaque")) {
    const anytime = [...filmStatesAt(prediction.plan, hour, { enabled: true, start: "00:00", end: "23:59" }, () => undefined).values()].some((c) => c.state === "opaque");
    const ownTime = space.regions.some((r) => r.shadingSchedule?.enabled);
    whyEmpty = !anytime
      ? "이 시각에는 보호 영역(가구의 보호 면)에 직사광선이 닿지 않아요. 가구 주변 바닥에만 햇빛이 닿아도 필름은 가리지 않아요."
      : !setting.enabled && !ownTime
        ? "차단 시간이 꺼져 있어서 필름이 가리지 않아요. 차단 시간 설정을 켜 주세요."
        : `설정한 차단 시간 밖이라 필름이 가리지 않아요.${setting.enabled ? ` (${setting.start}–${setting.end})` : ""}`;
  }
  const shaded = states
    ? new Set([...states].filter(([, c]) => c.state === "opaque").map(([i]) => i))
    : showShading ? shadedCells(space, schedule, hour) : new Set<number>();
  const m = win.marker;
  const sx = 1 / CELL_SIZE, sy = sx;
  const uEdges = filmCellEdges(win.width, cols);
  const vEdges = filmCellEdges(win.height, rows);
  const markerBox = marker && {
    x: (m.x - m.size / 2) * sx,
    y: (win.height - m.y - m.size / 2) * sy,
    width: m.size * sx,
    height: m.size * sy,
  };
  return <figure className="film-grid">
    <svg viewBox={`${-GAP} ${-GAP} ${win.width * sx + GAP * 2} ${win.height * sy + GAP * 2}`} role="img" aria-label={`${walls[win.wall]} 창문 필름 ${cols}×${rows}칸${showShading ? `, 가림 ${shaded.size}칸` : ""}`}>
      {Array.from({ length: cols * rows }, (_, i) => {
        const col = i % cols, fromBottom = rows - 1 - Math.floor(i / cols);
        const width = (uEdges[col + 1] - uEdges[col]) * sx;
        const height = (vEdges[fromBottom + 1] - vEdges[fromBottom]) * sy;
        const on = shaded.has(i);
        const state = states?.get(i);
        const warning = state?.state === "infeasible" || state?.state === "unknown";
        const label = state?.state === "infeasible" ? "보호 조건 충족 불가" : state?.state === "unknown" ? "판단 불가" : on ? "가림" : "열림";
        return <rect aria-hidden="true" key={i} className={on ? "cell shaded" : "cell"} style={warning ? { fill: state?.state === "infeasible" ? "var(--c-f8d7da)" : "var(--c-e2e5e9)", stroke: state?.state === "infeasible" ? "var(--c-a32b38)" : "var(--c-616b78)", strokeWidth: .06, strokeDasharray: state?.state === "unknown" ? ".12 .08" : undefined } : undefined} x={uEdges[col] * sx + width * GAP / 2} y={(win.height - vEdges[fromBottom + 1]) * sy + height * GAP / 2} width={width * (1 - GAP)} height={height * (1 - GAP)} rx=".14">
          <title>{`${Math.floor(i / cols) + 1}행 ${(i % cols) + 1}열 · ${label}${state?.reasons.length ? ` · ${state.reasons.join(", ")}` : ""}`}</title>
        </rect>;
      })}
      {markerBox && <rect aria-hidden="true" className="marker" {...markerBox} rx=".1"><title>QR 마커</title></rect>}
    </svg>
    <figcaption className="muted small">
      <span className="plan-legend film-legend" aria-hidden="true">
        {showShading && <span><i className="shaded" />가림</span>}
        <span><i className="open" />열림</span>
        {markerBox && <span><i className="marker" />QR 마커</span>}
      </span>
      {walls[win.wall]} · {m2(win.width)} × {m2(win.height)} m · {cols}×{rows}칸
      {showShading && ` · 가림 ${shaded.size}칸`}
      {showShading && <span className="example-note">{prediction ? " · 계산된 차단 계획" : " · 예시 칸 배치"}</span>}
      {whyEmpty && <p role="status">{whyEmpty}</p>}
      {counts.infeasible > 0 && <p role="status">보호 조건 충족 불가 {counts.infeasible}칸: 필름을 가장 어둡게 해도 보호 조건을 만족하지 못해요.</p>}
      {counts.unknown > 0 && <p role="status">판단 불가 {counts.unknown}칸: 일사량 정보가 부족해요.</p>}
    </figcaption>
  </figure>;
}

// A time as two pick lists (hour, minute in 10-minute steps) instead of the browser's typed time field,
// whose blinking segment cursor is hard to use on a phone. The value stays "HH:MM".
const hourLabel = (h: number) => `${h < 12 ? "오전" : "오후"} ${h % 12 === 0 ? 12 : h % 12}시`;
export function TimeSelect({ label, value, disabled, onChange }: { label: string; value: string; disabled: boolean; onChange: (value: string) => void }) {
  const [h = 0, m = 0] = value.split(":").map(Number);
  const two = (n: number) => String(n).padStart(2, "0");
  const minutes = [0, 10, 20, 30, 40, 50];
  if (!minutes.includes(m)) minutes.push(m);
  minutes.sort((a, b) => a - b);
  return <div className="field time-field" role="group" aria-label={label}>
    <span aria-hidden="true">{label}</span>
    <div className="time-select">
      <select aria-label={`${label} 시`} value={h} disabled={disabled} onChange={(e) => onChange(`${two(Number(e.target.value))}:${two(m)}`)}>
        {Array.from({ length: 24 }, (_, i) => <option key={i} value={i}>{hourLabel(i)}</option>)}
      </select>
      <select aria-label={`${label} 분`} value={m} disabled={disabled} onChange={(e) => onChange(`${two(h)}:${two(Number(e.target.value))}`)}>
        {minutes.map((x) => <option key={x} value={x}>{two(x)}분</option>)}
      </select>
    </div>
  </div>;
}

/** One furniture's own protected time. Off: it follows the space's blocking time. */
export function RegionTimeField({ base, value, onChange }: { base: ShadingTime; value: ShadingTime | undefined; onChange: (time: ShadingTime | undefined) => void }) {
  const own = !!value;
  const error = validateShadingTime(value);
  return <fieldset className="grade-picker region-time">
    <legend>보호 시간</legend>
    <div className="region-time-body">
      <label className="switch" aria-label="이 가구만 보호 시간 따로 정하기">
        <input type="checkbox" role="switch" checked={own} onChange={(e) => onChange(e.target.checked ? { enabled: true, start: base.start, end: base.end } : undefined)} />
        <span className="switch-track" aria-hidden="true" />
        <span className="switch-label">{own ? "이 가구만 따로 정함" : "공간의 차단 시간을 따라요"}</span>
      </label>
      {own && value && <div className="two-fields">
        <TimeSelect label="시작" value={value.start} disabled={false} onChange={(start) => onChange({ ...value, start })} />
        <TimeSelect label="종료" value={value.end} disabled={false} onChange={(end) => onChange({ ...value, end })} />
      </div>}
      {own && error && <p className="error" role="alert">{error}</p>}
      {!own && <p className="muted small">{base.enabled ? `공간 전체 ${base.start} ~ ${base.end}에 맞춰 막아요.` : "공간의 차단 시간이 꺼져 있어 막지 않아요."}</p>}
    </div>
  </fieldset>;
}

// WAR4.2: the user chooses when light may be blocked. The 24-hour bar shows that range and the
// time picked on the slider; the simplified sun times stay as small reference text only.
export function ShadingTimeControl({ space, value, onChange, sunSchedule, hour, onSave, dirty = false, saving = false, sunSource, compact = false, hideNote = false }: {
  space: Space;
  value: ShadingTime;
  onChange: (time: ShadingTime) => void;
  sunSchedule: Schedule;
  hour: number;
  onSave?: () => void;
  dirty?: boolean;
  saving?: boolean;
  // Where the sun times come from; without it they are the simplified preview calculation.
  sunSource?: { label: string; note?: ReactNode };
  compact?: boolean;
  // The forecast notes are shown elsewhere (below the settings) when set.
  hideNote?: boolean;
}) {
  const minute = Math.round(hour * 60);
  const regions = protectedRegions(space);
  const error = validateShadingTime(value);
  const start = timeToMinute(value.start), end = timeToMinute(value.end);
  const pct = (m: number) => `${(m / DAY_MINUTES) * 100}%`;
  const active = value.enabled && !error && start !== null && end !== null;
  return <section className="blocking-schedule shading-time">
    <div className="section-row">
      <h3>차단 시간 설정</h3>
      <label className="switch" aria-label="차단 시간 설정">
        <input type="checkbox" role="switch" checked={value.enabled} onChange={(e) => onChange({ ...value, enabled: e.target.checked })} />
        <span className="switch-track" aria-hidden="true" />
        <span className="switch-label">{value.enabled ? "켜짐" : "꺼짐"}</span>
      </label>
    </div>
    {!compact && <p className="muted small">
      {value.enabled ? "설정한 시간 안에서 햇빛이 보호 영역에 닿을 때만 필름을 가려요. 가구마다 따로 정하지 않은 가구는 이 시간을 따라요." : "꺼져 있으면 필름을 가리지 않아요. 켜고 차단할 시간을 정해 주세요."}
    </p>}
    <div className="two-fields">
      <TimeSelect label="시작" value={value.start} disabled={!value.enabled} onChange={(start) => onChange({ ...value, start })} />
      <TimeSelect label="종료" value={value.end} disabled={!value.enabled} onChange={(end) => onChange({ ...value, end })} />
    </div>
    {value.enabled && error && <p className="error" role="alert">{error}</p>}
    <div className="blocking-track" aria-hidden="true">
      {active && <span className="period" style={{ left: pct(start), width: pct(end - start) }} />}
      {!compact && <span className="now" style={{ left: pct(minute) }} />}
    </div>
    <div className="blocking-axis" aria-hidden="true">
      {[0, 6, 12, 18, 24].map((h) => <span key={h} style={{ left: pct(h * 60) }}>{String(h).padStart(2, "0")}</span>)}
    </div>
    {!compact && active && <p className="blocking-status" role="status">
      {`${value.start} ~ ${value.end} 차단 · 지금 선택한 ${formatMinute(minute)}은 ${minute >= start && minute < end ? "차단 시간" : "차단 시간 밖"}`}
    </p>}
    {!compact && (regions.length > 0 ? (sunSource?.note ? null : <ul className="sun-reference muted small">
      {regions.map((r) => {
        const periods = sunSchedule.get(r.id) ?? [];
        return <li key={r.id}>
          {r.name} · {sunSource?.label ?? "햇빛 닿는 시간(간이 계산)"} {periods.length ? periods.map((p) => `${formatMinute(p.arrival)}~${formatMinute(p.end)}`).join(", ") : sunSource ? "직사광이 닿지 않음" : "없음"}
        </li>;
      })}
    </ul>) : <p className="muted small">보호 영역이 없어 가릴 곳이 없습니다. D 등급은 채광을 우선해 가리지 않습니다.</p>)}
    {onSave && <button type="button" className="secondary" disabled={!dirty || saving || (value.enabled && !!error)} onClick={onSave}>
      {saving ? "저장 중…" : "차단 시간 저장"}
    </button>}
    {/* The forecast notes come after the save button so they do not split the form. */}
    {!compact && !hideNote && regions.length > 0 && sunSource?.note}
  </section>;
}

/** Groups the not-fully-protected cells by the time they were commanded, so the list reads as "08:00 · 4칸". */
function unmetByTime(logs: FilmApplicationLogEntry[], timezone?: string) {
  const groups = new Map<string, number>();
  for (const entry of logs) {
    const label = formatTimeLabel(entry.timestamp, timezone);
    groups.set(label, (groups.get(label) ?? 0) + 1);
  }
  return [...groups].slice(0, 3);
}

/**
 * The film as its own card: what is covered at the chosen time, and one button that sends the plan on.
 * The unmet-times list appears only when the film could not reach the wanted cover.
 */
export function VirtualFilmControl({ space, prediction, hour, setting, children }: { space: Space; prediction?: ShadingResult; hour: number; setting: ShadingTime; children?: ReactNode }) {
  const sceneId = space.serverSceneId;
  const win = resolveWindow(space);
  const [busy, setBusy] = useState(false);
  const [, setApplied] = useState<ScheduleApplyResponse | null>(null);
  const [windowState, setWindowState] = useState<WindowFilmStateResponse | null>(null);
  const [unmet, setUnmet] = useState<{ total: number; logs: FilmApplicationLogEntry[] } | null>(null);
  const [appliedLogs, setAppliedLogs] = useState<{ total: number; logs: FilmApplicationLogEntry[] } | null>(null);
  const [error, setError] = useState("");
  // The film state is read from the server per chosen time. The newest request always wins, and the
  // card says "계산 중" until it has the state for the time the slider shows now.
  const latest = useRef(0);
  const [loadedFor, setLoadedFor] = useState<string | undefined>();

  // The film follows the block times: stretches outside them are cut from the plan before it is read or applied.
  const rawPlan = prediction?.plan;
  const plan = useMemo(() => {
    if (!rawPlan) return undefined;
    try { return gatePlan(rawPlan, setting, (id) => space.regions.find((r) => r.id === id)?.shadingSchedule); } catch { return rawPlan; }
  }, [rawPlan, setting, space.regions]);
  // What the plan covers at the chosen time: the same count the film preview above shows.
  const planned = useMemo(() => {
    if (!rawPlan) return undefined;
    try {
      const states = filmStatesAt(rawPlan, hour, setting, (id) => space.regions.find((r) => r.id === id)?.shadingSchedule);
      return [...states.values()].filter((c) => c.state === "opaque").length;
    } catch { return undefined; }
  }, [rawPlan, hour, setting, space.regions]);
  // The server keeps the whole day's plan under this id, so one apply covers every hour of the day. The id follows the plan's
  // content: a changed block time or protection gives a new id, and the film then counts as not applied again.
  const planId = useMemo(() => {
    if (!plan) return undefined;
    const text = JSON.stringify(plan);
    let h1 = 0xdeadbeef, h2 = 0x41c6ce57;
    for (let i = 0; i < text.length; i++) {
      const c = text.charCodeAt(i);
      h1 = Math.imul(h1 ^ c, 2654435761);
      h2 = Math.imul(h2 ^ c, 1597334677);
    }
    return `ui-${(h1 >>> 0).toString(36)}${(h2 >>> 0).toString(36)}`;
  }, [plan]);
  const simulatedAt = plan ? new Date(Date.parse(plan.start_time) + Math.round(hour * 60) * 60_000).toISOString() : undefined;
  const timezone = space.site?.timezone;

  async function load(apply: boolean) {
    if (!sceneId || (apply && busy)) return;
    const mine = ++latest.current;
    setBusy(true);
    setError("");
    try {
      const result = apply && plan ? await applyFilmSchedule(sceneId, plan, simulatedAt, planId) : null;
      const [state, unmetRes, appliedRes] = await Promise.all([
        result ? Promise.resolve({ windows: result.windows }) : fetchFilmState(sceneId, simulatedAt),
        fetchFilmLogs(sceneId, { status: "target_unmet", limit: 500 }),
        fetchFilmLogs(sceneId, { status: "applied", limit: 20 }),
      ]);
      if (mine !== latest.current) return;
      if (result) setApplied(result);
      setWindowState(state.windows[0] ?? null);
      setUnmet({ total: unmetRes.total, logs: unmetRes.logs });
      setAppliedLogs({ total: appliedRes.total, logs: appliedRes.logs });
      setLoadedFor(simulatedAt);
    } catch (err) {
      if (mine === latest.current) setError(userMessage(err, "필름 상태를 불러오지 못했어요."));
    } finally {
      if (mine === latest.current) setBusy(false);
    }
  }

  async function setAllCellsOpacity(opacity: number) {
    if (!sceneId || !windowState || busy) return;
    const mine = ++latest.current;
    setBusy(true);
    setError("");
    try {
      const commands = Array.from({ length: windowState.film_rows }, (_, r) =>
        Array.from({ length: windowState.film_cols }, (_, c) => ({ row: r, col: c, opacity })),
      ).flat();
      const updated = await sendFilmCommands(sceneId, commands, windowState.window_id);
      const appliedRes = await fetchFilmLogs(sceneId, { status: "applied", limit: 20 });
      if (mine !== latest.current) return;
      setWindowState(updated);
      setAppliedLogs({ total: appliedRes.total, logs: appliedRes.logs });
    } catch (err) {
      if (mine === latest.current) setError(userMessage(err, "수동 필름 제어를 적용하지 못했어요."));
    } finally {
      if (mine === latest.current) setBusy(false);
    }
  }

  async function handleMarkerToggle() {
    if (!sceneId || !windowState || busy) return;
    const mine = ++latest.current;
    setBusy(true);
    setError("");
    try {
      const updated = await toggleFilmMarkerMode(sceneId, !windowState.marker_mode_active, {
        windowId: windowState.window_id,
      });
      if (mine !== latest.current) return;
      setWindowState(updated);
    } catch (err) {
      if (mine === latest.current) setError(userMessage(err, "마커 표시 상태를 바꾸지 못했어요."));
    } finally {
      if (mine === latest.current) setBusy(false);
    }
  }

  // Read the film's current state once the plan is ready, and again when the chosen time moves.
  // A short wait keeps a dragged slider from sending one request per step.
  useEffect(() => {
    if (!plan || !sceneId) return;
    const id = window.setTimeout(() => void load(false), 120);
    return () => window.clearTimeout(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sceneId, plan, simulatedAt]);

  if (!sceneId || !win) return null;

  // The film state belongs to the window it was read for. After the window changed (e.g. the example room's new full-wall window)
  // the server can still answer for the old grid, so a count from it must never be mixed with the plan of the new window.
  // Same grid rule as the film preview: a scene saved with the older rounding keeps its own cell counts.
  const grid = filmGrid(win, windowState ? { rows: windowState.film_rows, cols: windowState.film_cols } : undefined);
  const filmCurrent = !!windowState && windowState.film_rows === grid.rows && windowState.film_cols === grid.cols;
  const total = grid.rows * grid.cols;
  const covered = filmCurrent ? windowState.states.reduce((sum, row) => sum + row.filter((cell) => cell === "opaque").length, 0) : 0;
  const pending = !!plan && !error && loadedFor !== simulatedAt;
  // The server holds what was applied to the film; the plan is what the film should do. They differ until the plan is applied.
  const shown = Math.min(total, planned ?? covered);
  const notApplied = !pending && filmCurrent && planned !== undefined && planned !== covered;
  // Applied for the whole day, whatever time the slider shows: the server holds this very plan.
  const applied = !!planId && filmCurrent && windowState?.active_plan_id === planId;

  return (
    <section className="film-card" aria-label="필름">
      <h3>필름</h3>
      <div className="film-status" aria-live="polite">
        {windowState
          ? <>
              {pending
                ? <p>{formatTimeLabel(simulatedAt!, timezone)} 기준 <span className="muted">계산 중…</span></p>
                : <p>{formatTimeLabel(windowState.evaluated_at, timezone)} 기준 <strong>{total}칸 중 {shown}칸</strong> 가림</p>}
              <div className={pending ? "film-meter is-pending" : "film-meter"} role="img" aria-label={`전체 ${total}칸 중 ${shown}칸 가림`}><span style={{ width: `${total ? (shown / total) * 100 : 0}%` }} /></div>
              {notApplied && <p className="muted small">아직 필름에 적용하지 않았어요. 아래 버튼을 누르면 반영돼요.</p>}
            </>
          : <p className="muted small">{!plan ? "아직 계산된 차단 계획이 없어요." : busy ? "불러오는 중…" : "필름 상태를 불러오지 못했어요."}</p>}
      </div>
      {children}
      <button type="button" className="secondary" disabled={!plan || busy || applied} onClick={() => void load(true)}>
        {busy ? "적용 중…" : applied ? "적용됨" : "필름에 적용"}
      </button>
      {error && <p className="error" role="alert">{error}</p>}
      {unmet && unmet.total > 0 && (
        <div className="film-unmet muted small">
          <p>목표만큼 못 가린 칸이 {unmet.total}건 있어요.</p>
          <ul className="film-unmet-list">
            {unmetByTime(unmet.logs, timezone).map(([time, cells]) => <li key={time}>{time} · {cells}칸</li>)}
          </ul>
        </div>
      )}
      {import.meta.env.DEV && new URLSearchParams(location.search).has("test") && windowState && (
        <details className="film-dev-controls muted small">
          <summary>
            필름 제어 기록 · 수동 점검
            {appliedLogs && appliedLogs.total > 0 ? ` (${appliedLogs.total}건)` : ""}
          </summary>
          <div className="actions">
            <button type="button" className="text-button" disabled={busy} onClick={() => void setAllCellsOpacity(0)}>
              전체 투명
            </button>
            <button type="button" className="text-button" disabled={busy} onClick={() => void setAllCellsOpacity(1)}>
              전체 가림
            </button>
            <button type="button" className="text-button" disabled={busy} onClick={() => void handleMarkerToggle()}>
              {windowState.marker_mode_active ? "마커 표시 끄기" : "마커 표시 켜기"}
            </button>
          </div>
          {appliedLogs && appliedLogs.logs.length > 0 && (
            <ul className="film-unmet-list">
              {appliedLogs.logs.slice(0, 5).map((entry, idx) => (
                <li key={entry.log_id ?? `${entry.timestamp}-${entry.row}-${entry.col}-${idx}`}>
                  {formatTimeLabel(entry.timestamp, timezone)} · ({entry.row + 1}행, {entry.col + 1}열) {entry.previous_state === "opaque" ? "가림" : "투명"} → {entry.new_state === "opaque" ? "가림" : "투명"}
                </li>
              ))}
            </ul>
          )}
        </details>
      )}
    </section>
  );
}
