export type DraftListener<T> = (value: T, dirty: boolean) => void;

export class DraftStore<T> {
  private baseline: T;
  private current: T;
  private undoStack: T[] = [];
  private redoStack: T[] = [];
  private listeners = new Set<DraftListener<T>>();

  constructor(value: T) {
    this.baseline = structuredClone(value);
    this.current = structuredClone(value);
  }

  get value(): T {
    return structuredClone(this.current);
  }

  get baselineValue(): T {
    return structuredClone(this.baseline);
  }

  get dirty(): boolean {
    return JSON.stringify(this.current) !== JSON.stringify(this.baseline);
  }

  get canUndo(): boolean {
    return this.undoStack.length > 0;
  }

  get canRedo(): boolean {
    return this.redoStack.length > 0;
  }

  replace(value: T, record = true, notifyListeners = true): void {
    if (record) {
      this.undoStack.push(structuredClone(this.current));
      this.redoStack = [];
    }
    this.current = structuredClone(value);
    this.emit(notifyListeners);
  }

  mutate(mutator: (value: T) => void, notifyListeners = true): void {
    const next = structuredClone(this.current);
    mutator(next);
    this.replace(next, true, notifyListeners);
  }

  commit(value: T = this.current): void {
    this.baseline = structuredClone(value);
    this.current = structuredClone(value);
    this.undoStack = [];
    this.redoStack = [];
    this.emit();
  }

  reset(): void {
    this.current = structuredClone(this.baseline);
    this.undoStack = [];
    this.redoStack = [];
    this.emit();
  }

  undo(): void {
    const previous = this.undoStack.pop();
    if (!previous) return;
    this.redoStack.push(structuredClone(this.current));
    this.current = previous;
    this.emit();
  }

  redo(): void {
    const next = this.redoStack.pop();
    if (!next) return;
    this.undoStack.push(structuredClone(this.current));
    this.current = next;
    this.emit();
  }

  subscribe(listener: DraftListener<T>): () => void {
    this.listeners.add(listener);
    listener(this.value, this.dirty);
    return () => this.listeners.delete(listener);
  }

  private emit(notifyListeners = true): void {
    if (notifyListeners) {
      for (const listener of this.listeners) listener(this.value, this.dirty);
    }
    window.dispatchEvent(new CustomEvent("shiftplanner:draftchange"));
  }
}

const stores = new Map<string, DraftStore<unknown>>();

export function registerDraft<T>(key: string, store: DraftStore<T>): DraftStore<T> {
  stores.set(key, store as DraftStore<unknown>);
  window.dispatchEvent(new CustomEvent("shiftplanner:draftchange"));
  return store;
}

export function unregisterDraft(key: string): void {
  stores.delete(key);
  window.dispatchEvent(new CustomEvent("shiftplanner:draftchange"));
}

export function hasDirtyDrafts(): boolean {
  return [...stores.values()].some((store) => store.dirty);
}

export function dirtyDraftCount(): number {
  return [...stores.values()].filter((store) => store.dirty).length;
}

export function resetDirtyDrafts(): void {
  for (const store of stores.values()) {
    if (store.dirty) store.reset();
  }
}
