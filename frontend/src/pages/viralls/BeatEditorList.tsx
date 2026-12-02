import type { VirallsBeat, VirallsImpactFx, VirallsOrigAudioMode } from '../../api/types';
import { Badge } from '../../components/ui/Badge';
import { Input, Textarea } from '../../components/ui/Field';
import { cx } from '../../components/ui/cx';
import { vi } from '../../i18n/vi';

const IMPACT_OPTIONS: readonly VirallsImpactFx[] = [
  'none',
  'slow_push_in',
  'punch_zoom_shake',
  'freeze_red_callout',
  'slow_mo_twist',
];

const AUDIO_OPTIONS: readonly VirallsOrigAudioMode[] = ['mute', 'low', 'pause_listen'];

export interface BeatEditorListProps {
  beats: VirallsBeat[];
  selectedBeatId: string | null;
  heroBeatId: string;
  onSelectBeat: (beatId: string) => void;
  onUpdateBeat: (beatId: string, patch: Partial<VirallsBeat>) => void;
  onSetHeroBeat: (beatId: string) => void;
}

/** Danh sách beat tương tác: click chọn beat để chỉnh tâm `focus_xy` bên phải & sửa lời/hiệu ứng. */
export function BeatEditorList({
  beats,
  selectedBeatId,
  heroBeatId,
  onSelectBeat,
  onUpdateBeat,
  onSetHeroBeat,
}: BeatEditorListProps) {
  const T = vi.viralls;

  if (beats.length === 0) {
    return (
      <p className="rounded-inner border border-line bg-soft px-4 py-6 text-center text-small text-muted">
        {T.beatsEmpty}
      </p>
    );
  }

  return (
    <ul className="space-y-3" aria-label="Danh sách beat Viralls">
      {beats.map((beat) => {
        const active = beat.id === selectedBeatId;
        const isHero = beat.id === heroBeatId;
        const fxPct = Math.round(beat.focus_xy[0] * 100);
        const fyPct = Math.round(beat.focus_xy[1] * 100);

        return (
          <li
            key={beat.id}
            data-testid={`viralls-beat-${beat.id}`}
            onClick={() => onSelectBeat(beat.id)}
            className={cx(
              'cursor-pointer space-y-2.5 rounded-inner border p-3.5 transition-colors',
              active
                ? 'border-brand bg-card shadow-card'
                : 'border-line bg-soft/70 hover:border-line-input',
            )}
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation();
                    onSelectBeat(beat.id);
                  }}
                  aria-current={active ? 'true' : undefined}
                  className={cx(
                    'rounded-md px-2 py-0.5 text-tiny font-extrabold uppercase',
                    active ? 'bg-brand text-white' : 'bg-card text-text border border-line',
                  )}
                >
                  {beat.id}
                </button>
                <Badge tone="neutral">{beat.beat_role}</Badge>
                <Badge tone={beat.intensity >= 5 ? 'red' : 'yel'}>I{beat.intensity}</Badge>
                <span className="num text-tiny font-semibold text-muted">
                  {beat.src_start.toFixed(1)}s – {beat.src_end.toFixed(1)}s
                </span>
              </div>

              <div className="flex items-center gap-2">
                <span className="num rounded-pill bg-card px-2 py-0.5 text-tiny font-semibold text-muted border border-line">
                  Tâm {fxPct}% · {fyPct}%
                </span>
                <button
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation();
                    onSetHeroBeat(beat.id);
                  }}
                  aria-pressed={isHero}
                  className={cx('ui-chip ui-chip-sm', isHero && '!bg-primary !text-on-primary')}
                >
                  {isHero ? 'Khung bìa' : 'Đặt làm bìa'}
                </button>
              </div>
            </div>

            <div onClick={(e) => e.stopPropagation()}>
              <Textarea
                label={T.beatVoiceLabel}
                rows={2}
                value={beat.voice}
                onFocus={() => onSelectBeat(beat.id)}
                onChange={(e) => onUpdateBeat(beat.id, { voice: e.target.value })}
              />
            </div>

            <div
              className="flex flex-wrap items-center gap-3 pt-0.5"
              onClick={(e) => e.stopPropagation()}
            >
              <div className="space-y-1">
                <span className="block text-[11px] font-bold text-muted">{T.beatImpactLabel}</span>
                <div className="flex flex-wrap gap-1">
                  {IMPACT_OPTIONS.map((fx) => {
                    const selected = beat.impact_fx === fx;
                    return (
                      <button
                        key={fx}
                        type="button"
                        aria-pressed={selected}
                        onClick={() => onUpdateBeat(beat.id, { impact_fx: fx })}
                        className={cx(
                          'ui-chip ui-chip-sm',
                          selected && '!bg-primary !text-on-primary',
                        )}
                      >
                        {T.impactFxLabels[fx]}
                      </button>
                    );
                  })}
                </div>
              </div>

              <div className="space-y-1">
                <span className="block text-[11px] font-bold text-muted">{T.beatAudioLabel}</span>
                <div className="flex flex-wrap gap-1">
                  {AUDIO_OPTIONS.map((mode) => {
                    const selected = beat.orig_audio_mode === mode;
                    return (
                      <button
                        key={mode}
                        type="button"
                        aria-pressed={selected}
                        onClick={() => onUpdateBeat(beat.id, { orig_audio_mode: mode })}
                        className={cx(
                          'ui-chip ui-chip-sm',
                          selected && '!bg-primary !text-on-primary',
                        )}
                      >
                        {T.origAudioLabels[mode]}
                      </button>
                    );
                  })}
                </div>
              </div>
            </div>

            {beat.impact_fx === 'freeze_red_callout' && (
              <div onClick={(e) => e.stopPropagation()}>
                <Input
                  label={T.beatCalloutLabel}
                  placeholder={T.beatCalloutPlaceholder}
                  limit={32}
                  value={beat.callout_text ?? ''}
                  onFocus={() => onSelectBeat(beat.id)}
                  onChange={(e) => onUpdateBeat(beat.id, { callout_text: e.target.value })}
                />
              </div>
            )}
          </li>
        );
      })}
    </ul>
  );
}
