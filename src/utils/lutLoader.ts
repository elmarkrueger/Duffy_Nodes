// @ts-ignore - resolved at runtime by ComfyUI
import { api } from "COMFY_API";

export const LUTS_CATALOG_ROUTE = "/duffy/grading/luts";
export const LUT_BINARY_ROUTE = "/duffy/grading/lut";

const DLUT_HEADER_BYTES = 48;
const MAX_CLIENT_LUT_CACHE = 24;

export interface LutCatalogItem {
  id: string;
  name: string;
  category: string;
  top_category: string;
  size_bytes: number;
  mtime_ns: number;
}

export interface LutCatalogResponse {
  luts_dir_exists: boolean;
  count: number;
  categories: string[];
  items: LutCatalogItem[];
}

export interface ParsedBinaryLut {
  id: string;
  title: string;
  lutType: 1 | 3;
  size: number;
  domainMin: [number, number, number];
  domainMax: [number, number, number];
  rgbaFloat: Float32Array;
  _rgbaUint8?: Uint8Array;
}

// Bounded LRU cache (insertion order preserved by JS Map)
const lutCache = new Map<string, ParsedBinaryLut>();
const inFlight = new Map<string, Promise<ParsedBinaryLut>>();

export function clearClientLutCache(): void {
  lutCache.clear();
}

export function getLutRgbaUint8(lut: ParsedBinaryLut): Uint8Array {
  if (lut._rgbaUint8) return lut._rgbaUint8;
  const src = lut.rgbaFloat;
  const dst = new Uint8Array(src.length);
  for (let i = 0; i < src.length; i += 4) {
    dst[i] = Math.max(0, Math.min(255, Math.round(src[i] * 255)));
    dst[i + 1] = Math.max(0, Math.min(255, Math.round(src[i + 1] * 255)));
    dst[i + 2] = Math.max(0, Math.min(255, Math.round(src[i + 2] * 255)));
    dst[i + 3] = 255;
  }
  lut._rgbaUint8 = dst;
  return dst;
}

export function parseDlutBuffer(
  buffer: ArrayBuffer,
  id: string,
  headerTitle?: string | null
): ParsedBinaryLut {
  if (buffer.byteLength < DLUT_HEADER_BYTES) {
    throw new Error("Binary LUT payload is truncated.");
  }

  const view = new DataView(buffer);
  const magic =
    String.fromCharCode(
      view.getUint8(0),
      view.getUint8(1),
      view.getUint8(2),
      view.getUint8(3)
    );
  if (magic !== "DLUT") {
    throw new Error(`Unexpected LUT binary header: ${magic}`);
  }

  const version = view.getUint32(4, true);
  if (version !== 1) {
    throw new Error(`Unsupported DLUT version: ${version}`);
  }

  const rawType = view.getUint32(8, true);
  if (rawType !== 1 && rawType !== 3) {
    throw new Error(`Unsupported LUT type code: ${rawType}`);
  }
  const lutType: 1 | 3 = rawType;

  const size = view.getUint32(12, true);
  const expectedTexels = lutType === 3 ? size * size * size : size;
  const expectedFloats = expectedTexels * 3;
  const payloadBytes = buffer.byteLength - DLUT_HEADER_BYTES;
  if (payloadBytes < expectedFloats * 4) {
    throw new Error(
      `LUT payload size mismatch: expected ${expectedFloats * 4} bytes, got ${payloadBytes}.`
    );
  }

  const domainMin: [number, number, number] = [
    view.getFloat32(16, true),
    view.getFloat32(20, true),
    view.getFloat32(24, true),
  ];
  const domainMax: [number, number, number] = [
    view.getFloat32(28, true),
    view.getFloat32(32, true),
    view.getFloat32(36, true),
  ];

  const rgb = new Float32Array(buffer, DLUT_HEADER_BYTES, expectedFloats);
  const rgbaFloat = new Float32Array(expectedTexels * 4);
  for (let i = 0, j = 0; i < expectedFloats; i += 3, j += 4) {
    rgbaFloat[j] = rgb[i];
    rgbaFloat[j + 1] = rgb[i + 1];
    rgbaFloat[j + 2] = rgb[i + 2];
    rgbaFloat[j + 3] = 1.0;
  }

  let title = id.split("/").pop()?.replace(/\.cube$/i, "") || "LUT";
  if (headerTitle) {
    try {
      title = decodeURIComponent(headerTitle);
    } catch {
      title = headerTitle;
    }
  }

  return {
    id,
    title,
    lutType,
    size,
    domainMin,
    domainMax,
    rgbaFloat,
  };
}

export async function fetchLutCatalog(forceRefresh = false): Promise<LutCatalogResponse> {
  const url = forceRefresh ? `${LUTS_CATALOG_ROUTE}?refresh=1` : LUTS_CATALOG_ROUTE;
  const response = await api.fetchApi(url, { cache: "no-store" });
  if (!response.ok) {
    throw new Error(`Could not list LUT catalog (${response.status}).`);
  }
  const data = await response.json();
  return {
    luts_dir_exists: Boolean(data?.luts_dir_exists),
    count: Number(data?.count ?? 0),
    categories: Array.isArray(data?.categories) ? data.categories : [],
    items: Array.isArray(data?.items) ? data.items : [],
  };
}

export async function fetchBinaryLut(
  id: string,
  bypassCache = false
): Promise<ParsedBinaryLut> {
  if (!bypassCache && lutCache.has(id)) {
    const cached = lutCache.get(id)!;
    lutCache.delete(id);
    lutCache.set(id, cached);
    return cached;
  }

  if (!bypassCache && inFlight.has(id)) {
    return inFlight.get(id)!;
  }

  const promise = (async () => {
    const q = new URLSearchParams({ id });
    const response = await api.fetchApi(`${LUT_BINARY_ROUTE}?${q.toString()}`, {
      cache: bypassCache ? "reload" : "no-cache",
    });
    if (!response.ok) {
      let msg = `Failed to load LUT (${response.status})`;
      try {
        const errBody = await response.json();
        if (errBody?.message) msg = String(errBody.message);
      } catch {
        /* non-json error */
      }
      throw new Error(msg);
    }

    const buffer = await response.arrayBuffer();
    const headerTitle = response.headers.get("X-LUT-Title");
    const parsed = parseDlutBuffer(buffer, id, headerTitle);

    lutCache.set(id, parsed);
    while (lutCache.size > MAX_CLIENT_LUT_CACHE) {
      const oldestKey = lutCache.keys().next().value;
      if (oldestKey !== undefined) lutCache.delete(oldestKey);
    }
    return parsed;
  })();

  inFlight.set(id, promise);
  try {
    return await promise;
  } finally {
    inFlight.delete(id);
  }
}
