import { useState } from 'react';
import type { VirallsCandidate } from '../../api/types';
import { ErrorNote } from '../../components/ErrorNote';
import { SearchIcon } from '../../components/icons';
import { Badge } from '../../components/ui/Badge';
import { Button } from '../../components/ui/Button';
import { Input } from '../../components/ui/Field';
import { vi } from '../../i18n/vi';
import { formatDuration } from '../../utils/format';

export interface RadarPanelProps {
  busy: boolean;
  error: unknown;
  candidates: VirallsCandidate[];
  onScan: (queryOrHandle: string) => void;
  onSelectCandidate: (candidate: VirallsCandidate) => void;
}

/** Radar quét kênh @handle / từ khóa không tải video (0 MB), trả Top 5 clip đề xuất. */
export function RadarPanel({
  busy,
  error,
  candidates,
  onScan,
  onSelectCandidate,
}: RadarPanelProps) {
  const T = vi.viralls;
  const [query, setQuery] = useState('');

  const handleSubmit = () => {
    const clean = query.trim();
    if (clean) onScan(clean);
  };

  return (
    <div className="space-y-3">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-end">
        <div className="min-w-0 flex-1">
          <Input
            label={T.radarInputLabel}
            placeholder={T.radarInputPlaceholder}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                e.preventDefault();
                handleSubmit();
              }
            }}
          />
        </div>
        <Button
          tone="ink"
          size="md"
          busy={busy}
          disabled={!query.trim() || busy}
          icon={<SearchIcon size={15} />}
          onClick={handleSubmit}
        >
          {T.radarScanBtn}
        </Button>
      </div>

      {Boolean(error) && <ErrorNote error={error} />}

      {candidates.length === 0 ? (
        <p className="rounded-inner border border-line bg-soft px-3 py-3 text-small text-muted">
          {T.radarEmpty}
        </p>
      ) : (
        <ul className="space-y-2.5" aria-label={T.sourceTabRadar}>
          {candidates.map((item) => (
            <li
              key={item.video_id || item.url}
              className="flex flex-col gap-3 rounded-inner border border-line bg-soft p-3 sm:flex-row sm:items-center"
            >
              {item.thumbnail ? (
                <img
                  src={item.thumbnail}
                  alt={item.title}
                  loading="lazy"
                  decoding="async"
                  className="h-20 w-32 shrink-0 rounded-lg border border-line object-cover bg-card"
                />
              ) : (
                <div className="flex h-20 w-32 shrink-0 items-center justify-center rounded-lg border border-line bg-card text-tiny text-muted">
                  Clip
                </div>
              )}

              <div className="min-w-0 flex-1 space-y-1">
                <div className="flex flex-wrap items-center gap-1.5">
                  <Badge tone="viralls">Điểm {item.viral_score}/100</Badge>
                  {item.channel && <Badge tone="neutral">{item.channel}</Badge>}
                  <span className="num text-tiny font-semibold text-muted">
                    {formatDuration(item.duration || item.duration_sec)}
                    {item.view_count > 0
                      ? ` · ${item.view_count.toLocaleString('vi-VN')} lượt xem`
                      : ''}
                  </span>
                </div>
                <p className="line-clamp-1 text-small font-bold text-text">{item.title}</p>
                {item.curiosity_hook && (
                  <p className="line-clamp-1 text-tiny font-semibold text-brand">
                    {item.curiosity_hook}
                  </p>
                )}
                {item.reason && <p className="line-clamp-2 text-tiny text-muted">{item.reason}</p>}
              </div>

              <Button
                tone="brand"
                size="sm"
                className="shrink-0"
                onClick={() => onSelectCandidate(item)}
              >
                {T.radarPickBtn}
              </Button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
