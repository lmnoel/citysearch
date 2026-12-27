export interface AutocompleteItem {
  value: string;
  count?: number;
  inWiki?: boolean;
  subtitle?: string;
  meta?: unknown;
}

interface AutocompleteOptions {
  input: HTMLInputElement;
  fetchItems: (query: string, signal: AbortSignal) => Promise<AutocompleteItem[]>;
  getQuery: (inputValue: string) => string;
  applyValue: (item: AutocompleteItem) => void;
  minChars?: number;
  debounceMs?: number;
  emptyText?: string;
  loadingText?: string;
}

function formatCount(count: number): string {
  if (count >= 1_000_000) return `${(count / 1_000_000).toFixed(1)}M`;
  if (count >= 1_000) return `${(count / 1_000).toFixed(count >= 10_000 ? 0 : 1)}k`;
  return String(count);
}

export function attachAutocomplete(options: AutocompleteOptions): () => void {
  const {
    input,
    fetchItems,
    getQuery,
    applyValue,
    minChars = 0,
    debounceMs = 180,
    emptyText = "No matching tags",
    loadingText = "Searching Taginfo…",
  } = options;

  let menu: HTMLDivElement | null = null;
  let items: AutocompleteItem[] = [];
  let activeIndex = -1;
  let timerId: number | null = null;
  let abortController: AbortController | null = null;
  let isFocused = false;

  const closeMenu = (): void => {
    if (menu) {
      menu.remove();
      menu = null;
    }
    items = [];
    activeIndex = -1;
  };

  const positionMenu = (): void => {
    if (!menu) return;
    const rect = input.getBoundingClientRect();
    const spaceBelow = window.innerHeight - rect.bottom - 12;
    const width = Math.max(rect.width, 210);
    const left = Math.min(rect.left, window.innerWidth - width - 10);
    menu.style.left = `${Math.max(8, left)}px`;
    menu.style.width = `${width}px`;
    if (spaceBelow < 150 && rect.top > 180) {
      menu.style.top = "auto";
      menu.style.bottom = `${window.innerHeight - rect.top + 4}px`;
      menu.style.maxHeight = `${Math.min(220, rect.top - 16)}px`;
    } else {
      menu.style.bottom = "auto";
      menu.style.top = `${rect.bottom + 4}px`;
      menu.style.maxHeight = `${Math.max(120, Math.min(220, spaceBelow))}px`;
    }
  };

  const updateActive = (): void => {
    if (!menu) return;
    const rows = menu.querySelectorAll<HTMLButtonElement>(".ac-item");
    rows.forEach((row, idx) => {
      row.classList.toggle("active", idx === activeIndex);
      if (idx === activeIndex) {
        row.scrollIntoView({ block: "nearest" });
      }
    });
  };

  const choose = (item: AutocompleteItem): void => {
    applyValue(item);
    closeMenu();
  };

  const renderMenu = (loading: boolean, errorMsg?: string): void => {
    if (!isFocused) {
      closeMenu();
      return;
    }
    if (!menu) {
      menu = document.createElement("div");
      menu.className = "ac-menu";
      document.body.append(menu);
    }
    menu.replaceChildren();

    if (loading) {
      const note = document.createElement("div");
      note.className = "ac-note";
      note.textContent = loadingText;
      menu.append(note);
      positionMenu();
      return;
    }

    if (errorMsg) {
      const note = document.createElement("div");
      note.className = "ac-note ac-error";
      note.textContent = errorMsg;
      menu.append(note);
      positionMenu();
      return;
    }

    if (items.length === 0) {
      const note = document.createElement("div");
      note.className = "ac-note";
      note.textContent = emptyText;
      menu.append(note);
      positionMenu();
      return;
    }

    items.forEach((item, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `ac-item${idx === activeIndex ? " active" : ""}`;
      btn.addEventListener("mousedown", (event) => {
        // Prevent blur from closing menu before selection runs.
        event.preventDefault();
        choose(item);
      });

      const left = document.createElement("div");
      left.className = "ac-main";

      const label = document.createElement("span");
      label.className = "ac-value";
      label.textContent = item.value;
      left.append(label);

      if (item.subtitle) {
        const sub = document.createElement("span");
        sub.className = "ac-sub";
        sub.textContent = item.subtitle;
        left.append(sub);
      }

      const meta = document.createElement("div");
      meta.className = "ac-meta";
      if (item.inWiki) {
        const wiki = document.createElement("span");
        wiki.className = "ac-wiki";
        wiki.textContent = "wiki";
        meta.append(wiki);
      }
      if (typeof item.count === "number") {
        const count = document.createElement("span");
        count.className = "ac-count";
        count.textContent = formatCount(item.count);
        meta.append(count);
      }

      btn.append(left);
      if (meta.childElementCount > 0) {
        btn.append(meta);
      }
      menu!.append(btn);
    });
    positionMenu();
  };

  const triggerFetch = (): void => {
    if (input.disabled || !isFocused) {
      closeMenu();
      return;
    }
    const query = getQuery(input.value);
    if (query.length < minChars) {
      closeMenu();
      return;
    }

    if (abortController) {
      abortController.abort();
    }
    abortController = new AbortController();
    const currentSignal = abortController.signal;

    renderMenu(true);
    fetchItems(query, currentSignal)
      .then((results) => {
        if (currentSignal.aborted || !isFocused) return;
        items = results;
        activeIndex = results.length > 0 ? 0 : -1;
        renderMenu(false);
      })
      .catch((err) => {
        if (currentSignal.aborted) return;
        if (err instanceof DOMException && err.name === "AbortError") return;
        items = [];
        renderMenu(false, "Autocomplete unavailable");
      });
  };

  const scheduleFetch = (): void => {
    if (timerId !== null) {
      window.clearTimeout(timerId);
    }
    timerId = window.setTimeout(triggerFetch, debounceMs);
  };

  const onFocus = (): void => {
    isFocused = true;
    scheduleFetch();
  };

  const onInput = (): void => {
    isFocused = true;
    scheduleFetch();
  };

  const onBlur = (): void => {
    isFocused = false;
    if (timerId !== null) {
      window.clearTimeout(timerId);
      timerId = null;
    }
    if (abortController) {
      abortController.abort();
      abortController = null;
    }
    closeMenu();
  };

  const onKeyDown = (event: KeyboardEvent): void => {
    if (!menu || items.length === 0) return;
    if (event.key === "ArrowDown") {
      event.preventDefault();
      activeIndex = (activeIndex + 1) % items.length;
      updateActive();
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      activeIndex = (activeIndex - 1 + items.length) % items.length;
      updateActive();
    } else if (event.key === "Enter" && activeIndex >= 0 && items[activeIndex]) {
      event.preventDefault();
      choose(items[activeIndex]);
    } else if (event.key === "Escape") {
      event.preventDefault();
      closeMenu();
    }
  };

  const onViewportChange = (): void => {
    positionMenu();
  };

  input.addEventListener("focus", onFocus);
  input.addEventListener("input", onInput);
  input.addEventListener("blur", onBlur);
  input.addEventListener("keydown", onKeyDown);
  window.addEventListener("resize", onViewportChange);
  window.addEventListener("scroll", onViewportChange, true);

  return () => {
    onBlur();
    input.removeEventListener("focus", onFocus);
    input.removeEventListener("input", onInput);
    input.removeEventListener("blur", onBlur);
    input.removeEventListener("keydown", onKeyDown);
    window.removeEventListener("resize", onViewportChange);
    window.removeEventListener("scroll", onViewportChange, true);
  };
}
