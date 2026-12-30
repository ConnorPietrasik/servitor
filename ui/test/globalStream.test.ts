import { beforeEach, describe, expect, it, vi } from "vitest";
import { subscribeGlobal } from "../src/api";

class FakeEventSource {
  static instances: FakeEventSource[] = [];
  readonly url: string;
  readonly listeners = new Map<string, ((ev: Event) => void)[]>();
  closed = false;

  constructor(url: string) {
    this.url = url;
    FakeEventSource.instances.push(this);
  }

  addEventListener(name: string, fn: EventListener) {
    const list = this.listeners.get(name) ?? [];
    list.push(fn);
    this.listeners.set(name, list);
  }

  close() {
    this.closed = true;
  }

  emit(name: string, data: unknown, id?: number) {
    const ev = {
      data: JSON.stringify(data),
      lastEventId: id ? String(id) : "",
    } as MessageEvent;
    for (const fn of this.listeners.get(name) ?? []) fn(ev);
  }
}

beforeEach(() => {
  FakeEventSource.instances = [];
  vi.stubGlobal("EventSource", FakeEventSource);
});

describe("global stream sharing", () => {
  it("a full subscriber and a view subscriber share one socket", () => {
    const fullNames: string[] = [];
    const viewNames: string[] = [];
    let fullGaps = 0;
    let viewGaps = 0;
    const closeFull = subscribeGlobal(
      (name) => fullNames.push(name),
      () => { fullGaps += 1; },
      undefined,
    );
    const closeView = subscribeGlobal(
      (name) => viewNames.push(name),
      () => { viewGaps += 1; },
      ["file_kept", "lib_deleted"],
    );

    expect(FakeEventSource.instances.length).toBe(1);
    expect(FakeEventSource.instances[0].url).not.toContain("kinds=");
    const es = FakeEventSource.instances[0];
    es.emit("file_kept", { detail: "x" }, 1);
    es.emit("agent_start", {}, 2);
    es.emit("gap", {}, 3);
    expect(fullNames).toEqual(["file_kept", "agent_start"]);
    expect(viewNames).toEqual(["file_kept"]);
    expect(fullGaps).toBe(1);
    expect(viewGaps).toBe(1);

    closeView();
    expect(es.closed).toBe(false);
    closeFull();
    expect(es.closed).toBe(true);
    vi.unstubAllGlobals();
  });

  it("without a full subscriber, same views share and different views keep subset sockets", () => {
    const namesA: string[] = [];
    const namesA2: string[] = [];
    const namesB: string[] = [];
    const closeA1 = subscribeGlobal(
      (name) => namesA.push(name),
      () => {},
      ["file_kept", "lib_deleted"],
    );
    const closeA2 = subscribeGlobal(
      (name) => namesA2.push(name),
      () => {},
      ["lib_deleted", "file_kept"],
    );
    const closeB = subscribeGlobal(
      (name) => namesB.push(name),
      () => {},
      ["keep_deleted"],
    );

    expect(FakeEventSource.instances.length).toBe(2);
    const urls = FakeEventSource.instances.map((i) => i.url);
    expect(urls.some((u) => u.includes("kinds=file_kept,lib_deleted"))).toBe(true);
    expect(urls.some((u) => u.includes("kinds=keep_deleted"))).toBe(true);
    const aStream = FakeEventSource.instances.find((i) =>
      i.url.includes("kinds=file_kept,lib_deleted"))!;
    const bStream = FakeEventSource.instances.find((i) =>
      i.url.includes("kinds=keep_deleted"))!;

    aStream.emit("file_kept", {}, 1);
    aStream.emit("keep_deleted", {}, 2);
    bStream.emit("keep_deleted", {}, 3);
    bStream.emit("file_kept", {}, 4);
    expect(namesA).toEqual(["file_kept"]);
    expect(namesA2).toEqual(["file_kept"]);
    expect(namesB).toEqual(["keep_deleted"]);

    closeA1();
    expect(aStream.closed).toBe(false);
    closeA2();
    expect(aStream.closed).toBe(true);
    expect(bStream.closed).toBe(false);
    closeB();
    expect(bStream.closed).toBe(true);
    vi.unstubAllGlobals();
  });

  it("a sharing-mode change resyncs the listeners it moves", () => {
    const viewNames: string[] = [];
    const fullNames: string[] = [];
    let viewGaps = 0;
    let fullGaps = 0;
    const closeView = subscribeGlobal(
      (name) => viewNames.push(name),
      () => { viewGaps += 1; },
      ["file_kept"],
    );
    expect(FakeEventSource.instances.length).toBe(1);
    expect(FakeEventSource.instances[0].url).toContain("kinds=file_kept");

    const closeFull = subscribeGlobal(
      (name) => fullNames.push(name),
      () => { fullGaps += 1; },
      undefined,
    );
    expect(FakeEventSource.instances.length).toBe(2);
    expect(FakeEventSource.instances[0].closed).toBe(true);
    expect(FakeEventSource.instances[1].url).not.toContain("kinds=");
    expect(viewGaps).toBe(1);
    expect(fullGaps).toBe(0);
    FakeEventSource.instances[1].emit("file_kept", {}, 4);
    expect(viewNames).toEqual(["file_kept"]);
    expect(fullNames).toEqual(["file_kept"]);

    closeFull();
    expect(FakeEventSource.instances.length).toBe(3);
    expect(FakeEventSource.instances[1].closed).toBe(true);
    expect(FakeEventSource.instances[2].url).toContain("kinds=file_kept");
    expect(viewGaps).toBe(2);
    FakeEventSource.instances[2].emit("file_kept", {}, 5);
    expect(viewNames).toEqual(["file_kept", "file_kept"]);

    closeView();
    expect(FakeEventSource.instances[2].closed).toBe(true);
    vi.unstubAllGlobals();
  });
});
