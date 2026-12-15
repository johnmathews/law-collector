import { ApiClient } from './client'

/** The app's one client; main.ts sets what happens when the session ends. */
export const api = new ApiClient()
