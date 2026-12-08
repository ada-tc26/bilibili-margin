import { optionalFetch, PrivacyBlocked } from '../shared/privacy';
import { loadSettings } from '../shared/settings';
import { WEATHER_LOCATION_KEY, validLocation, type IpLocateResult, type Loc, type WeatherLocation, type WeatherLocationMessage } from '../shared/weather-location';

let locating: Promise<IpLocateResult> | null = null;

async function fetchIpLocation(): Promise<IpLocateResult> {
  try {
    const response = await optionalFetch('ip', 'https://ipwho.is/?fields=success,city,latitude,longitude');
    if (!response.ok) {
      return {
        ok: false,
        reason: 'http',
        status: response.status,
        error: response.status === 429 ? 'IP 粗定位请求过于频繁，请手动选择城市' : 'IP 粗定位暂时不可用，请选择城市',
      };
    }
    const r = await response.json() as { success?: unknown; city?: unknown; latitude?: unknown; longitude?: unknown };
    const loc: Loc = {
      name: typeof r?.city === 'string' && r.city ? r.city : '当前位置',
      lat: r?.latitude as number,
      lon: r?.longitude as number,
    };
    if (!r?.success || !validLocation(loc)) {
      return { ok: false, reason: 'invalid', error: 'IP 粗定位失败，请选择城市' };
    }
    return { ok: true, loc };
  } catch (error) {
    if (error instanceof PrivacyBlocked) return { ok: false, reason: 'privacy' };
    if ((error as { name?: string })?.name === 'AbortError') {
      const settings = await loadSettings().catch(() => null);
      if (settings && (!settings.enabled || !settings.privacyExternal)) return { ok: false, reason: 'privacy' };
      return { ok: false, reason: 'timeout' };
    }
    if (error instanceof TypeError) return { ok: false, reason: 'network' };
    return { ok: false, reason: 'invalid', error: 'IP 粗定位失败，请选择城市' };
  }
}

/** Run IP lookup in the extension background so page Origin headers (e.g. bilibili.com) do not trigger shared-domain 429 limits. */
export function locateIpLocation(): Promise<IpLocateResult> {
  if (!locating) {
    locating = fetchIpLocation().finally(() => { locating = null; });
  }
  return locating;
}

/** Called through the worker's existing serial queue so late IP replies cannot overwrite manual choices. */
export async function handleWeatherLocation(m: WeatherLocationMessage): Promise<{ ok: boolean; state: WeatherLocation }> {
  const raw = (await chrome.storage.local.get(WEATHER_LOCATION_KEY))[WEATHER_LOCATION_KEY] as WeatherLocation | undefined;
  const state: WeatherLocation = { revision: Number.isSafeInteger(raw?.revision) ? raw!.revision : 0, loc: validLocation(raw?.loc) ? raw!.loc : null };
  if (m.op === 'read') {
    // Only migrate an old explicit selection; old automatic positions have no expiry or reliable source.
    if (!raw && validLocation(m.legacy) && m.legacy.manual === true) {
      state.loc = { ...m.legacy, manual: true }; state.revision++;
      await chrome.storage.local.set({ [WEATHER_LOCATION_KEY]: state });
    }
    return { ok: true, state };
  }
  if (m.op === 'auto' && (m.revision !== state.revision || state.loc?.manual)) return { ok: false, state };
  if (m.op !== 'clear' && (m.op !== 'manual' && m.op !== 'auto' || !validLocation(m.loc))) return { ok: false, state };
  state.loc = m.op === 'clear' ? null : { name: m.loc.name, lat: m.loc.lat, lon: m.loc.lon,
    ...(m.loc.region ? { region: m.loc.region } : {}), manual: m.op === 'manual', at: Date.now() };
  state.revision++;
  await chrome.storage.local.set({ [WEATHER_LOCATION_KEY]: state });
  return { ok: true, state };
}
