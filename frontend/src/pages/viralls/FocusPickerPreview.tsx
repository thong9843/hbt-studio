import type { MouseEvent } from 'react';
import { vi } from '../../i18n/vi';
import type { VirallsBeat } from '../../api/types';
import { SafeZoneOverlay, type SafeZonePlatform } from '../../components/SafeZoneOverlay';

export function clampFocusCoord(v: number): number {
  const clamped = Math.min(0.95, Math.max(0.05, Number.isFinite(v) ? v : 0.5));
  return Math.round(clamped * 10000) / 10000;
}

export interface FocusPickerPreviewProps {
  beat: VirallsBeat | null;
  frameUrl: string | null;
  safeZone: SafeZonePlatform;
  onChangeFocus: (next: [number, number]) => void;
}

/**
 * Sân khấu Chỉnh tâm `focus_xy` trên khung 9:16:
 * Click bất kỳ điểm nào trên ảnh -> tính tỷ lệ `(x, y)` kẹp trong `[0.05, 0.95]`.
 */
export function FocusPickerPreview({
  beat,
  frameUrl,
  safeZone,
  onChangeFocus,
}: FocusPickerPreviewProps) {
  const T = vi.viralls;
  const fx = beat ? clampFocusCoord(beat.focus_xy[0]) : 0.5;
  const fy = beat ? clampFocusCoord(beat.focus_xy[1]) : 0.5;

  const handleClick = (e: MouseEvent<HTMLDivElement>) => {
    if (!beat) return;
    const rect = e.currentTarget.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return;
    const relX = (e.clientX - rect.left) / rect.width;
    const relY = (e.clientY - rect.top) / rect.height;
    onChangeFocus([clampFocusCoord(relX), clampFocusCoord(relY)]);
  };

  return (
    <div className="space-y-2.5">
      <div
        role="button"
        tabIndex={beat ? 0 : -1}
        aria-label={T.focusHint}
        data-testid="focus-picker-canvas"
        onClick={handleClick}
        onKeyDown={(e) => {
          if (!beat) return;
          const step = 0.05;
          if (e.key === 'ArrowLeft') {
            e.preventDefault();
            onChangeFocus([clampFocusCoord(fx - step), fy]);
          } else if (e.key === 'ArrowRight') {
            e.preventDefault();
            onChangeFocus([clampFocusCoord(fx + step), fy]);
          } else if (e.key === 'ArrowUp') {
            e.preventDefault();
            onChangeFocus([fx, clampFocusCoord(fy - step)]);
          } else if (e.key === 'ArrowDown') {
            e.preventDefault();
            onChangeFocus([fx, clampFocusCoord(fy + step)]);
          }
        }}
        className="relative mx-auto aspect-[9/16] w-full max-w-[300px] cursor-crosshair select-none overflow-hidden rounded-[22px]"
        style={{
          background: 'linear-gradient(160deg, #1E1B4B 0%, #312E81 55%, #1E293B 100%)',
          border: '2px solid rgba(129, 140, 248, 0.35)',
          boxShadow: '0 16px 36px -8px rgba(49, 46, 129, 0.28)',
        }}
      >
        {frameUrl ? (
          <img
            src={frameUrl}
            alt={beat ? `Khung hình ${beat.id}` : 'Khung xem trước Viralls'}
            loading="lazy"
            decoding="async"
            draggable={false}
            className="h-full w-full object-contain pointer-events-none"
          />
        ) : (
          <div className="flex h-full w-full items-center justify-center px-4 text-center text-small font-semibold text-indigo-100/80">
            {beat
              ? `Beat ${beat.id} (${beat.src_start.toFixed(1)}s–${beat.src_end.toFixed(1)}s)`
              : T.beatsEmpty}
          </div>
        )}

        <SafeZoneOverlay platform={safeZone} />

        {beat && (
          <div
            aria-hidden="true"
            data-testid="focus-reticle"
            style={{
              left: `${fx * 100}%`,
              top: `${fy * 100}%`,
              transform: 'translate(-50%, -50%)',
            }}
            className="pointer-events-none absolute z-20 flex h-8 w-8 items-center justify-center rounded-full border-2 border-[#D9232E] bg-[#D9232E]/20 shadow-sm"
          >
            <span className="h-2 w-2 rounded-full bg-[#D9232E]" />
          </div>
        )}
      </div>

      <div className="flex items-center justify-between gap-2 px-1 text-tiny">
        <span className="text-muted">
          {beat ? `${beat.id} · ${beat.beat_role}` : 'Chưa chọn beat'}
        </span>
        <span
          data-testid="focus-coords"
          className="num rounded-pill bg-soft px-2.5 py-0.5 font-bold text-text"
        >
          Tâm: {Math.round(fx * 100)}% · {Math.round(fy * 100)}%
        </span>
      </div>
    </div>
  );
}
