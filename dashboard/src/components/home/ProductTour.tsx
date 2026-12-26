import { useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  PRODUCT_SCREENSHOTS,
  wrapShowcaseIndex,
} from "@/lib/productShowcase";
import { padOrdinal } from "@/lib/homeRuntime";
import "../../styles/productTour.css";

/**
 * Interactive product tour: every screenshot stays visible in the rail while
 * the stage renders the active capture large. The stage opens a keyboard
 * dismissible lightbox so authentic UI detail can be inspected at full size.
 */
export function ProductTour() {
  const [activeIndex, setActiveIndex] = useState(0);
  const [lightboxIndex, setLightboxIndex] = useState<number | null>(null);
  const titleId = useId();
  const lightboxOpen = lightboxIndex !== null;
  const closeButtonRef = useRef<HTMLButtonElement>(null);
  const openerRef = useRef<HTMLElement | null>(null);
  const lightboxPanelRef = useRef<HTMLDivElement>(null);
  const total = PRODUCT_SCREENSHOTS.length;
  const active = PRODUCT_SCREENSHOTS[activeIndex] ?? PRODUCT_SCREENSHOTS[0]!;
  const lightboxActive =
    lightboxIndex === null ? null : (PRODUCT_SCREENSHOTS[lightboxIndex] ?? PRODUCT_SCREENSHOTS[0]!);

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
    <div className="pt-tour" role="region" aria-labelledby={titleId}>
      <div className="pt-stage-card">
        <div className="pt-chrome">
          <span className="pt-dots" aria-hidden="true"><i /><i /><i /></span>
          <span className="pt-chrome-path"><b>ULTIMATEAGENTS</b><i aria-hidden="true">/</i>产品实景<i aria-hidden="true">/</i><em>{active.tag}</em></span>
          <span className="pt-chrome-count">{padOrdinal(activeIndex + 1)} <i>/</i> {padOrdinal(total)}</span>
        </div>

        <div className={`pt-stage pt-tone-${active.tone}`}>
          <button
            type="button"
            className="pt-stage-open"
            onClick={() => openLightbox(activeIndex)}
            aria-label={`放大查看截图：${active.title}`}
          >
            <img
              key={active.id}
              className="pt-stage-image"
              src={active.src}
              alt={active.alt}
              width={1600}
              height={active.id === "command-center" ? 900 : 1100}
              decoding="async"
              draggable={false}
            />
            <span className="pt-stage-zoom" aria-hidden="true">⤢ 点击放大</span>
          </button>
          <button
            type="button"
            className="pt-arrow pt-arrow-prev"
            onClick={() => step(-1)}
            aria-label="上一张功能截图"
          >←</button>
          <button
            type="button"
            className="pt-arrow pt-arrow-next"
            onClick={() => step(1)}
            aria-label="下一张功能截图"
          >→</button>
        </div>

        <div className={`pt-info pt-tone-${active.tone}`} aria-live="polite">
          <div className="pt-info-head">
            <span className="pt-info-tag">{active.tag}</span>
            <small>{active.subtitle}</small>
          </div>
          <h3>{active.title}</h3>
          <p>{active.description}</p>
          <ul className="pt-points" aria-label="功能要点">
            {active.points.map((point) => (
              <li key={point}><i aria-hidden="true" />{point}</li>
            ))}
          </ul>
        </div>
      </div>

      <aside className="pt-rail-card" aria-label="全部功能截图">
        <div className="pt-rail-head">
          <span id={titleId}>全部截图</span>
          <small>{total} 张 · 真实界面</small>
        </div>
        <div className="pt-rail">
          {PRODUCT_SCREENSHOTS.map((shot, index) => (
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
                  height={shot.id === "command-center" ? 315 : 385}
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
          <span><i aria-hidden="true">←</i><i aria-hidden="true">→</i> 切换画面</span>
          <span>点击画面查看全尺寸</span>
        </div>
      </aside>

      {lightboxOpen && lightboxActive && lightboxIndex !== null && createPortal(
        <div
          className="pt-lightbox"
          role="dialog"
          aria-modal="true"
          aria-label={`功能截图预览：${lightboxActive.title}`}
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
                  aria-label="上一张功能截图"
                >←</button>
                <button
                  type="button"
                  onClick={() => {
                    const next = wrapShowcaseIndex(lightboxIndex, 1);
                    setLightboxIndex(next);
                    setActiveIndex(next);
                  }}
                  aria-label="下一张功能截图"
                >→</button>
                <button
                  ref={closeButtonRef}
                  type="button"
                  className="pt-lightbox-close"
                  onClick={() => setLightboxIndex(null)}
                  aria-label="关闭截图预览"
                >关闭 <kbd>Esc</kbd></button>
              </div>
            </div>
            <div className="pt-lightbox-stage">
              <img
                key={lightboxActive.id}
                src={lightboxActive.src}
                alt={lightboxActive.alt}
                width={1600}
                height={lightboxActive.id === "command-center" ? 900 : 1100}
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
