import pkg from "../../package.json";

/**
 * The web app's own version, read from package.json so the sidebar can never
 * drift from what was actually released.
 */
export const APP_VERSION: string = pkg.version;
