/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_API_URL: string
  /** Public origin that serves event collection (embedded recorder snippet). */
  readonly VITE_PUBLIC_INGEST_URL?: string
}

interface ImportMeta {
  readonly env: ImportMetaEnv
}
