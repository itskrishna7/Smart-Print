export interface Order {
  order_id: string;
  customer_id: number | null;
  owner_id: number;
  branch_id: number;
  filename: string;
  total_pages: number;
  bw_pages: number;
  color_pages: number;
  total_price: number | string;
  payment_status: string;
  order_status: string;
  estimated_completion: string | null;
  created_at: string;
}

export interface InventoryItem {
  inventory_id: number;
  branch_id: number;
  item_name: string;
  current_stock: number;
  minimum_stock: number;
  unit_measure: string;
  last_restocked: string;
}

export interface Printer {
  printer_id: number;
  branch_id: number;
  printer_name: string;
  model: string;
  status: string;
  last_seen: string;
}

export interface Analysis {
  status: string;
  message?: string;
  total_pages: number;
  bw_pages: number;
  color_pages: number;
  analyzed_price: number;
  forced_bw_price: number;
  documents: AnalyzedDocument[];
  recommendations: PrintRecommendation[];
}

export interface AnalyzedDocument {
  filename: string;
  sha256: string;
  total_pages: number;
  bw_pages: number;
  color_pages: number;
  blank_pages: number[];
  duplicate: boolean;
  duplicate_of: string | null;
  category: string;
  category_method: string;
  paper_size: string;
  orientation: string;
  potential_cutoff_pages: number[];
  low_resolution_images: Array<{ page_number: number; effective_dpi: number; message: string }>;
  estimated_average_page_coverage_percent: number;
  coverage_note: string;
}

export interface PrintRecommendation {
  filename: string;
  type: string;
  title: string;
  detail: string;
  paper_size?: string;
  orientation?: string;
  color_mode?: string;
  paper_sheets_saved?: number;
  price_savings?: number | null;
  reason?: string;
}

export interface PrintingProfile {
  profile_id: number;
  owner_id?: number;
  profile_name: string;
  printer_id: number | null;
  paper_size: string;
  orientation: string;
  color_mode: string;
  duplex: boolean;
  quality: string;
  copies: number;
}

export interface ReprintSearchItem {
  order_id: string;
  owner_id: number;
  filename: string;
  total_pages: number;
  bw_pages: number;
  color_pages: number;
  total_price: number | string;
  order_status: string;
  created_at: string;
  customer_name: string | null;
  customer_phone: string | null;
}

export interface OrderDocument {
  filename: string;
  url: string;
  total_pages: number | null;
  bw_pages: number | null;
  color_pages: number | null;
}

export interface OrderPrintSettings {
  order_id: string;
  profile_id: number | null;
  printer_id: number | null;
  paper_size: string;
  orientation: string;
  color_mode: string;
  duplex: boolean;
  quality: string;
  copies: number;
  owner_confirmed: boolean;
}

export interface ApiResult<T> {
  status: string;
  message?: string;
  data?: T;
}

export class ApiError extends Error {
  status: number;

  constructor(message: string, status = 0) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

const RETRYABLE_GATEWAY_STATUSES = new Set([502, 503, 504]);
const API_RETRY_DELAYS_MS = [1500, 3000, 5000];
const STORAGE_PUT_RETRY_DELAYS_MS = [500, 1500];
let lastWakeAttemptMs = 0;

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, ms));
}

export function wakeBackend(): void {
  const now = Date.now();
  if (now - lastWakeAttemptMs < 60_000) return;
  lastWakeAttemptMs = now;
  void fetch("/health", { method: "GET", cache: "no-store" }).catch(() => {
    // Best-effort warm-up ping for cold-started backend instances.
  });
}

function canRetryRequest(path: string, method: string, isGatewayResponse: boolean): boolean {
  if (method === "GET" || method === "HEAD" || method === "OPTIONS") return true;
  if (isGatewayResponse) return true;
  return path === "/upload/presign" || path === "/analyze/" || path === "/session/";
}

export async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const method = (init?.method || "GET").toUpperCase();
  const maxAttempts = API_RETRY_DELAYS_MS.length + 1;

  for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
    let response: Response;
    try {
      response = await fetch(path, init);
    } catch {
      if (attempt < maxAttempts - 1 && canRetryRequest(path, method, true)) {
        await sleep(API_RETRY_DELAYS_MS[attempt]);
        continue;
      }
      throw new ApiError("The server is waking up or unreachable. Please try again in a moment.", 0);
    }

    const isJson = Boolean(response.headers.get("content-type")?.includes("application/json"));
    if (!isJson) {
      if (response.status === 429) {
        throw new ApiError("Too many requests. Please wait a moment and retry.", 429);
      }
      if (
        RETRYABLE_GATEWAY_STATUSES.has(response.status)
        && attempt < maxAttempts - 1
        && canRetryRequest(path, method, true)
      ) {
        await sleep(API_RETRY_DELAYS_MS[attempt]);
        continue;
      }
      if (RETRYABLE_GATEWAY_STATUSES.has(response.status)) {
        throw new ApiError(
          "The server is waking up or temporarily unavailable. Please try again in a moment.",
          response.status,
        );
      }
      throw new ApiError(
        `Request failed (${response.status}): the server returned an unexpected response.`,
        response.status,
      );
    }

    const result = (await response.json()) as T & { status?: string; message?: string; detail?: string };
    if (
      RETRYABLE_GATEWAY_STATUSES.has(response.status)
      && attempt < maxAttempts - 1
      && canRetryRequest(path, method, false)
    ) {
      await sleep(API_RETRY_DELAYS_MS[attempt]);
      continue;
    }
    if (!response.ok || result.status === "error") {
      throw new ApiError(
        result.message || result.detail || `Request failed (${response.status})`,
        response.status,
      );
    }
    return result;
  }

  throw new ApiError("The server is waking up or temporarily unavailable. Please try again in a moment.", 503);
}

export function postFormWithProgress<T>(
  path: string,
  data: FormData,
  onProgress: (progress: number) => void,
): Promise<T> {
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open("POST", path);
    request.upload.addEventListener("progress", (event) => {
      if (event.lengthComputable) onProgress(Math.round((event.loaded / event.total) * 100));
    });
    request.addEventListener("load", () => {
      let result: T & { status?: string; message?: string; detail?: string };
      try {
        result = JSON.parse(request.responseText) as T & { status?: string; message?: string };
      } catch {
        reject(new Error("The server returned an invalid response."));
        return;
      }
      if (request.status < 200 || request.status >= 300 || result.status === "error") {
        reject(new Error(result.message || result.detail || `Upload failed (${request.status})`));
        return;
      }
      resolve(result);
    });
    request.addEventListener("error", () => reject(new Error("Could not connect to the server.")));
    request.addEventListener("abort", () => reject(new Error("Upload was cancelled.")));
    request.send(data);
  });
}

export interface PresignedUpload {
  upload_token: string;
  files: Array<{ filename: string; size: number; url: string }>;
}

export async function uploadFilesToStorage(
  files: File[],
  onProgress: (progress: number) => void,
): Promise<string | null> {
  let intent: PresignedUpload;
  try {
    intent = await api<PresignedUpload>("/upload/presign", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        files: files.map((file) => ({ filename: file.name, size: file.size })),
      }),
    });
  } catch (error) {
    if (error instanceof Error && error.message === "Direct uploads are not enabled.") return null;
    throw error;
  }
  const totalBytes = files.reduce((total, file) => total + file.size, 0);
  const sentBytes = files.map(() => 0);

  const uploadSingleFile = async (upload: { url: string }, file: File, index: number): Promise<void> => {
    const maxAttempts = STORAGE_PUT_RETRY_DELAYS_MS.length + 1;
    for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
      try {
        await new Promise<void>((resolve, reject) => {
          const request = new XMLHttpRequest();
          request.open("PUT", upload.url);
          request.setRequestHeader("Content-Type", "application/pdf");
          request.upload.addEventListener("progress", (event) => {
            if (!event.lengthComputable) return;
            sentBytes[index] = event.loaded;
            onProgress(Math.round((sentBytes.reduce((sum, value) => sum + value, 0) / totalBytes) * 100));
          });
          request.addEventListener("load", () => {
            if (request.status < 200 || request.status >= 300) {
              reject(new ApiError(`Document upload failed (${request.status}).`, request.status));
              return;
            }
            sentBytes[index] = file.size;
            onProgress(Math.round((sentBytes.reduce((sum, value) => sum + value, 0) / totalBytes) * 100));
            resolve();
          });
          request.addEventListener("error", () => reject(new ApiError("Could not connect to document storage.", 0)));
          request.addEventListener("abort", () => reject(new ApiError("Document upload was cancelled.", -1)));
          request.send(file);
        });
        return;
      } catch (error) {
        const status = error instanceof ApiError ? error.status : 0;
        const retryable = status === 0 || status === 429 || (status >= 500 && status < 600);
        if (attempt < maxAttempts - 1 && retryable) {
          sentBytes[index] = 0;
          await sleep(STORAGE_PUT_RETRY_DELAYS_MS[attempt]);
          continue;
        }
        throw error;
      }
    }
  };

  await Promise.all(intent.files.map((upload, index) => uploadSingleFile(upload, files[index], index)));
  return intent.upload_token;
}

export function money(value: number | string): string {
  return new Intl.NumberFormat("en-IN", {
    style: "currency",
    currency: "INR",
    maximumFractionDigits: 2,
  }).format(Number(value) || 0);
}

export function formatDate(value: string | null): string {
  if (!value) return "Not set";
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? value
    : new Intl.DateTimeFormat("en-IN", { dateStyle: "medium", timeStyle: "short" }).format(date);
}
