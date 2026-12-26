import { useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  PRODUCT_SCREENSHOTS,
  wrapShowcaseIndex,
} from "@/lib/productShowcase";
import { PRODUCT_PAGE_COPY, type ProductLanguage } from "@/lib/productPageCopy";
import { padOrdinal } from "@/lib/homeRuntime";
import "../../styles/productTour.css";

/**
 * Interactive product tour: every screenshot stays visible in the rail while
 * the stage renders the active capture large. The stage opens a keyboard
 * dismissible lightbox so authentic UI detail can be inspected at full size.
 */
export function ProductTour({ language = "zh" }: { language?: ProductLanguage }) {
  const [activeIndex, setActiveIndex] = useState(0);
  const [lightboxIndex, setLightboxIndex] = useState<number | null>(null);
  const titleId = useId();
  const lightboxOpen = lightboxIndex !== null;
  const closeButtonRef = useRef<HTMLButtonElement>(null);
  const openerRef = useRef<HTMLElement | null>(null);
  const lightboxPanelRef = useRef<HTMLDivElement>(null);
  const total = PRODUCT_SCREENSHOTS.length;
  const labels = PRODUCT_PAGE_COPY[language].tour;
  const screenshotCopy = PRODUCT_PAGE_COPY[language].tourScreenshotCopy;
  const shots = PRODUCT_SCREENSHOTS.map((shot) => {
    const localized = screenshotCopy[shot.id as keyof typeof screenshotCopy] ?? screenshotCopy["realtime-click"];
    return {
      id: shot.id,
      tone: shot.tone,
      src: shot.src,
      thumb: shot.thumb,
      ...localized,
    };
  });
  const active = shots[activeIndex] ?? shots[0]!;
  const lightboxActive =
    lightboxIndex === null ? null : (shots[lightboxIndex] ?? shots[0]!);

  const step = (direction: number) => {
    setActiveIndex((index) => wrapShowcaseIndex(index, direction));
  };

  const openLightbox = (index: number) => {
    openerRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setActiveIndex(index);
    setLightboxIndex(index);
  };

  useEffect(() => {
    if (!lightboxOpen) return;
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    closeButtonRef.current?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setLightboxIndex(null);
        return;
      }
      if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
        event.preventDefault();
        const direction = event.key === "ArrowRight" ? 1 : -1;
        setLightboxIndex((index) => (index === null ? null : wrapShowcaseIndex(index, direction)));
        setActiveIndex((index) => wrapShowcaseIndex(index, direction));
      }
      if (event.key === "Tab") {
        const panel = lightboxPanelRef.current;
        if (!panel) return;
        const focusable = Array.from(panel.querySelectorAll<HTMLElement>("button, a[href], [tabindex]:not([tabindex='-1'])"));
        if (focusable.length === 0) return;
        const first = focusable[0]!;
        const last = focusable[focusable.length - 1]!;
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first.focus();
        }
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      document.body.style.overflow = previousOverflow;
      openerRef.current?.focus();
    };
  }, [lightboxOpen]);

  return (
    <div className={`pt-tour pt-lang-${language}`} role="region" aria-labelledby={titleId} lang={language === "en" ? "en" : "zh-CN"}>
      <div className="pt-stage-card">
        <div className="pt-chrome">
          <span className="pt-dots" aria-hidden="true"><i /><i /><i /></span>
          <span className="pt-chrome-path"><b>ULTIMATEAGENTS</b><i aria-hidden="true">/</i>{labels.chromePath}<i aria-hidden="true">/</i><em>{active.tag}</em></span>
          <span className="pt-chrome-count">{padOrdinal(activeIndex + 1)} <i>/</i> {padOrdinal(total)}</span>
        </div>

        <div className={`pt-stage pt-tone-${active.tone}`}>
          <button
            type="button"
            className="pt-stage-open"
            onClick={() => openLightbox(activeIndex)}
            aria-label={`${labels.zoomAriaPrefix}${active.title}`}
          >
            <img
              key={active.id}
              className="pt-stage-image"
              src={active.src}
              alt={active.alt}
              width={1600}
              height={active.id === "command-center" ? 900 : active.id === "operator-login" || active.id === "login-feedback" ? 800 : 1100}
              decoding="async"
              draggable={false}
            />
            <span className="pt-stage-zoom" aria-hidden="true">{labels.zoom}</span>
          </button>
          <button
            type="button"
            className="pt-arrow pt-arrow-prev"
            onClick={() => step(-1)}
            aria-label={labels.prevAria}
          >←</button>
          <button
            type="button"
            className="pt-arrow pt-arrow-next"
            onClick={() => step(1)}
            aria-label={labels.nextAria}
          >→</button>
        </div>

        <div className={`pt-info pt-tone-${active.tone}`} aria-live="polite">
          <div className="pt-info-head">
            <span className="pt-info-tag">{active.tag}</span>
            <small>{active.subtitle}</small>
          </div>
          <h3>{active.title}</h3>
          <p>{active.description}</p>
          <ul className="pt-points" aria-label={labels.highlightsAria}>
            {active.points.map((point) => (
              <li key={point}><i aria-hidden="true" />{point}</li>
            ))}
          </ul>
        </div>
      </div>

      <aside className="pt-rail-card" aria-label={labels.railAria}>
        <div className="pt-rail-head">
          <span id={titleId}>{labels.railTitle}</span>
          <small>{total}{labels.railCountSuffix}</small>
        </div>
        <div className="pt-rail">
          {shots.map((shot, index) => (
            <button
              key={shot.id}
              type="button"
              className={`pt-rail-item pt-tone-${shot.tone} ${index === activeIndex ? "is-active" : ""}`}
              onClick={() => setActiveIndex(index)}
              aria-pressed={index === activeIndex}
              aria-label={`${padOrdinal(index + 1)} ${shot.title}`}
            >
              <span className="pt-rail-thumb">
                <img
                  src={shot.thumb}
                  alt=""
                  width={560}
                  height={shot.id === "command-center" ? 315 : shot.id === "operator-login" || shot.id === "login-feedback" ? 367 : 385}
                  decoding="async"
                  draggable={false}
                />
                <em>{padOrdinal(index + 1)}</em>
              </span>
              <span className="pt-rail-copy">
                <small>{shot.tag}</small>
                <strong>{shot.title}</strong>
                <span>{shot.subtitle}</span>
              </span>
              <span className="pt-rail-mark" aria-hidden="true">→</span>
            </button>
          ))}
        </div>
        <div className="pt-rail-foot">
          <span><i aria-hidden="true">←</i><i aria-hidden="true">→</i> {labels.railSwitch}</span>
          <span>{labels.railHint}</span>
        </div>
      </aside>

      {lightboxOpen && lightboxActive && lightboxIndex !== null && createPortal(
        <div
          className="pt-lightbox"
          role="dialog"
          aria-modal="true"
          aria-label={`${labels.lightboxAriaPrefix}${lightboxActive.title}`}
          onClick={() => setLightboxIndex(null)}
        >
          <div ref={lightboxPanelRef} className="pt-lightbox-panel" onClick={(event) => event.stopPropagation()}>
            <div className="pt-lightbox-head">
              <div className="pt-lightbox-title">
                <span className={`pt-lightbox-tag pt-tone-${lightboxActive.tone}`}>{lightboxActive.tag}</span>
                <strong>{lightboxActive.title}</strong>
                <small>{padOrdinal(lightboxIndex + 1)} / {padOrdinal(total)}</small>
              </div>
              <div className="pt-lightbox-actions">
                <button
                  type="button"
                  onClick={() => {
                    const next = wrapShowcaseIndex(lightboxIndex, -1);
                    setLightboxIndex(next);
                    setActiveIndex(next);
                  }}
                  aria-label={labels.prevAria}
                >←</button>
                <button
                  type="button"
                  onClick={() => {
                    const next = wrapShowcaseIndex(lightboxIndex, 1);
                    setLightboxIndex(next);
                    setActiveIndex(next);
                  }}
                  aria-label={labels.nextAria}
                >→</button>
                <button
                  ref={closeButtonRef}
                  type="button"
                  className="pt-lightbox-close"
                  onClick={() => setLightboxIndex(null)}
                  aria-label={labels.lightboxCloseAria}
                >{labels.lightboxClose} <kbd>Esc</kbd></button>
              </div>
            </div>
            <div className="pt-lightbox-stage">
              <img
                key={lightboxActive.id}
                src={lightboxActive.src}
                alt={lightboxActive.alt}
                width={1600}
                height={lightboxActive.id === "command-center" ? 900 : lightboxActive.id === "operator-login" || lightboxActive.id === "login-feedback" ? 800 : 1100}
                decoding="async"
                draggable={false}
              />
            </div>
            <div className={`pt-lightbox-caption pt-tone-${lightboxActive.tone}`}>
              <p>{lightboxActive.description}</p>
              <ul className="pt-points">
                {lightboxActive.points.map((point) => (
                  <li key={point}><i aria-hidden="true" />{point}</li>
                ))}
              </ul>
            </div>
          </div>
        </div>,
        document.body,
      )}
    </div>
  );
}
