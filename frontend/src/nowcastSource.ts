import type { NowcastComparisonResponse } from "./spaceApi.ts";

export type NowcastSourceNote = { tone: "info" | "warning"; text: string };

/** "HH:mm" in Seoul, or null for a value that is not a time (formatting would throw). */
const clock = (iso: string): string | null => {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return null;
  return new Intl.DateTimeFormat("ko-KR", {
    timeZone: "Asia/Seoul",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(date);
};

/**
 * One line that says where the forecast chart's numbers come from, taken only from what the
 * server stored: the source of each point, whether it fell back, and the rollout mode.
 */
export function nowcastSourceNote(
  data: NowcastComparisonResponse,
): NowcastSourceNote | null {
  const points = data.points ?? [];
  if (points.length === 0) return null;
  if (points.every((p) => p.prediction_source === "unavailable")) {
    return {
      tone: "warning",
      text: "예측 값 수신 실패. 잠시 후 다시 확인 필요.",
    };
  }
  const ai = points.filter((p) => p.prediction_source === "ai_model");
  if (ai.length > 0) {
    // In normal operation the 10 and 30 minute values are AI and the 60 minute value is the
    // general forecast, so say which values are which instead of describing the whole chart.
    const others = points.filter((p) => p.prediction_source !== "ai_model");
    const minutes = (list: typeof points) =>
      `${list.map((p) => p.horizon_minutes).join("·")}분`;
    const observed = ai.map((p) => p.kma_observed_at).find((value) => value);
    const time = observed ? clock(observed) : null;
    const suffix = time ? ` (관측 ${time})` : "";
    if (others.length === 0) {
      return {
        tone: "info",
        text: `${minutes(ai)} 값 모두 기상청 관측 기반 AI 예측이에요${suffix}`,
      };
    }
    const replaced = others.some(
      (p) => p.fallback_used && p.fallback_reason !== "low_solar_elevation",
    );
    // Only the replaced case is shown to the user (a warning), so it is the short one.
    return replaced
      ? { tone: "warning", text: `${minutes(others)} 값: 기상청 관측 없음, 일반 날씨 예보로 대체` }
      : {
          tone: "info",
          text: `${minutes(ai)} 값은 기상청 관측 기반 AI 예측, ${minutes(others)} 값은 일반 날씨 예보예요${suffix}`,
        };
  }
  const fallbacks = points.filter(
    (p) => p.fallback_used || p.prediction_source === "open_meteo_fallback",
  );
  if (fallbacks.length > 0) {
    // At night the AI is skipped because the sun is low, not because the observation is missing.
    if (fallbacks.every((p) => p.fallback_reason === "low_solar_elevation")) {
      return {
        tone: "info",
        text: "해가 낮아 AI 예측 대신 일반 날씨 예보를 써요",
      };
    }
    return {
      tone: "warning",
      text: "기상청 관측 없음, 일반 날씨 예보로 대체",
    };
  }
  if (data.rollout_mode === "shadow") {
    return {
      tone: "info",
      text: "AI 예측은 시험 운영 중이라 비교만 하고, 화면의 값은 일반 날씨 예보 기준이에요",
    };
  }
  return { tone: "info", text: "일반 날씨 예보 기준이에요" };
}

/** "11월 30일 14:32 기준 예측" in the space's time zone, from the time the run was made; empty when the time is not valid. */
export function nowcastBasisLabel(data: NowcastComparisonResponse, timeZone: string): string {
  const date = new Date(data.prediction_origin);
  if (Number.isNaN(date.getTime())) return "";
  try {
    const parts = new Intl.DateTimeFormat("ko-KR", { timeZone, month: "long", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false }).formatToParts(date);
    const get = (type: string) => parts.find((p) => p.type === type)?.value ?? "";
    return `${get("month")} ${get("day")}일 ${get("hour")}:${get("minute")} 기준 예측`;
  } catch {
    return "";
  }
}
