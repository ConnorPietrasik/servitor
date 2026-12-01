// noVNC ships ES modules without type declarations. The surface this app uses
// is declared here — RFB is an EventTarget whose lifecycle events (connect,
// disconnect, …) arrive as CustomEvents.
declare module "@novnc/novnc" {
  interface RfbCredentials {
    password?: string;
    target?: string;
  }
  interface RfbOptions {
    shared?: boolean;
    credentials?: RfbCredentials;
    repeaterID?: string;
    wsProtocols?: string[];
  }
  interface RfbDetail {
    detail?: { status?: string; reason?: string; level?: string };
  }
  export default class RFB extends EventTarget {
    constructor(target: HTMLElement, url: string | URL, options?: RfbOptions);
    scaleViewport: boolean;
    clipViewport: boolean;
    resizeSession: boolean;
    viewOnly: boolean;
    focus(): void;
    disconnect(): void;
    addEventListener(
      type: "connect" | "disconnect" | "securityfailure" | "credentialsrequired",
      listener: (ev: RfbDetail) => void,
    ): void;
  }
}
