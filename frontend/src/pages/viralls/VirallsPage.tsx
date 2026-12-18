import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useMemo, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { api } from '../../api/endpoints';
import type {
  VirallsBeat,
  VirallsCalloutRevealMode,
  VirallsCandidate,
  VirallsDirectorModel,
  VirallsFrameLayout,
  VirallsNarrativeMode,
  VirallsNarrativeTone,
  VirallsPreflightReport,
  VirallsProject,
  VirallsProjectDetail,
  VirallsTargetDurationPreset,
  VirallsThumbnailPreset,
} from '../../api/types';
import { ConfirmDialog } from '../../components/ConfirmDialog';
import { ErrorNote } from '../../components/ErrorNote';
import { SafeZoneOverlay, SafeZoneToolbar } from '../../components/SafeZoneOverlay';
import { useSafeZone } from '../../hooks/useSafeZone';
import { StudioTopBar } from '../../components/studio/StudioTopBar';
import { CopyIcon, DownloadIcon, SparklesIcon } from '../../components/icons';
import { Badge } from '../../components/ui/Badge';
import { Button } from '../../components/ui/Button';
import { Card } from '../../components/ui/Card';
import { Input, Textarea } from '../../components/ui/Field';
import { SegmentedControl } from '../../components/ui/SegmentedControl';
import { StudioSelect } from '../../components/ui/StudioSelect';
import { Switch } from '../../components/ui/Switch';
import { cx } from '../../components/ui/cx';
import { useRenderJobStatus } from '../../hooks/renderJob';
import { useReleaseVideoOnUnmount } from '../../hooks/useReleaseVideoOnUnmount';
import { useToast } from '../../hooks/toast';
import { vi } from '../../i18n/vi';
import { BeatEditorList } from './BeatEditorList';
import { FocusPickerPreview } from './FocusPickerPreview';
import { RadarPanel } from './RadarPanel';

const NEW_PROJECT_OPT = '__new__';

const PRESET_OPTIONS: { id: VirallsThumbnailPreset; label: string }[] = [
  { id: 'red_spotlight', label: vi.viralls.presets.red_spotlight },
  { id: 'split_contrast', label: vi.viralls.presets.split_contrast },
  { id: 'editorial_hook', label: vi.viralls.presets.editorial_hook },
];

const CALLOUT_MODE_OPTIONS: { id: VirallsCalloutRevealMode; label: string }[] = [
  { id: 'tease_then_reveal', label: vi.viralls.calloutRevealModes.tease_then_reveal },
  { id: 'direct_highlight', label: vi.viralls.calloutRevealModes.direct_highlight },
  { id: 'off', label: vi.viralls.calloutRevealModes.off },
];

const DURATION_PRESET_OPTIONS: { id: VirallsTargetDurationPreset; label: string }[] = [
  { id: 'short_30s', label: vi.viralls.durationPresets.short_30s },
  { id: 'short_45s', label: vi.viralls.durationPresets.short_45s },
  { id: 'standard_65s', label: vi.viralls.durationPresets.standard_65s },
  { id: 'story_100s', label: vi.viralls.durationPresets.story_100s },
  { id: 'deep_180s', label: vi.viralls.durationPresets.deep_180s },
];

function formatMmss(sec: number): string {
  const s = Math.max(0, Math.round(sec));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

function parseRefUrlsText(raw: string): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const part of raw.split(/[\n,]+/)) {
    const trimmed = part.trim();
    if (trimmed && !seen.has(trimmed)) {
      seen.add(trimmed);
      out.push(trimmed);
    }
  }
  return out;
}

function VirallsVideoStage({
  src,
  safeZone,
}: {
  src: string;
  safeZone: ReturnType<typeof useSafeZone>['platform'];
}) {
  const videoRef = useRef<HTMLVideoElement | null>(null);
  useReleaseVideoOnUnmount(videoRef, src);

  return (
    <div
      className="relative mx-auto aspect-[9/16] w-full max-w-[300px] overflow-hidden rounded-[22px]"
      style={{
        background: 'linear-gradient(160deg, #1E1B4B 0%, #312E81 55%, #1E293B 100%)',
        border: '2px solid rgba(129, 140, 248, 0.35)',
        boxShadow: '0 16px 36px -8px rgba(49, 46, 129, 0.28)',
      }}
    >
      <video
        ref={videoRef}
        src={src}
        controls
        playsInline
        preload="none"
        className="h-full w-full object-contain"
      />
      <SafeZoneOverlay platform={safeZone} />
    </div>
  );
}

export function VirallsPage() {
  const T = vi.viralls;
  const queryClient = useQueryClient();
  const toast = useToast();
  const renderStatus = useRenderJobStatus();
  const { platform: safeZone, setPlatform: setSafeZone } = useSafeZone('none');
  const [searchParams, setSearchParams] = useSearchParams();
  const urlSlug = (searchParams.get('slug') ?? '').trim();

  const [sourceTab, setSourceTab] = useState<'topic' | 'link' | 'radar'>('topic');
  const [rightTab, setRightTab] = useState<'focus' | 'storyboard' | 'video'>('focus');
  const [videoMode, setVideoMode] = useState<'final' | 'preview'>('final');

  // Form Tạo dự án Topic-Chat / Guided-Link / Radar
  const [topicPrompt, setTopicPrompt] = useState('');
  const [sourceUrl, setSourceUrl] = useState('');
  const [storyAngle, setStoryAngle] = useState('');
  const [createFrameLayout, setCreateFrameLayout] = useState<VirallsFrameLayout>('smart_blur');
  const [createTone, setCreateTone] = useState<VirallsNarrativeTone>('shock_twist');
  const [createNarrativeMode, setCreateNarrativeMode] =
    useState<VirallsNarrativeMode>('plot_twist_misdirect');
  const [createVoiceId, setCreateVoiceId] = useState('adam_bua');
  const [createDirectorModel, setCreateDirectorModel] =
    useState<VirallsDirectorModel>('gemini-3.5-flash-lite');
  const [createDurationPreset, setCreateDurationPreset] =
    useState<VirallsTargetDurationPreset>('standard_65s');
  const [createContextOpen, setCreateContextOpen] = useState(false);
  const [createContextNotes, setCreateContextNotes] = useState('');
  const [createRefUrlsText, setCreateRefUrlsText] = useState('');
  const [radarCandidates, setRadarCandidates] = useState<VirallsCandidate[]>([]);

  // Dự án đang chọn & bản nháp biên tập
  const [selectedSlug, setSelectedSlug] = useState<string>(urlSlug);
  const [draft, setDraft] = useState<VirallsProject | null>(null);
  const [dirty, setDirty] = useState(false);
  const [editContextOpen, setEditContextOpen] = useState(false);
  const [editRefUrlsText, setEditRefUrlsText] = useState('');
  const [selectedBeatId, setSelectedBeatId] = useState<string | null>(null);
  const [preflightReport, setPreflightReport] = useState<VirallsPreflightReport | null>(null);
  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);
  const [bgmPlaying, setBgmPlaying] = useState(false);
  const bgmAudioRef = useRef<HTMLAudioElement | null>(null);

  const handledJobIdsRef = useRef<Set<string>>(new Set());

  const listQuery = useQuery({
    queryKey: ['viralls-projects'],
    queryFn: api.listVirallsProjects,
  });

  const voicesQuery = useQuery({
    queryKey: ['voices'],
    queryFn: api.listVoices,
    staleTime: 60_000,
    retry: false,
  });

  const musicQuery = useQuery({
    queryKey: ['music'],
    queryFn: api.listMusic,
    staleTime: 60_000,
    retry: false,
  });

  // Đồng bộ slug từ URL (?slug=...) hoặc tự chọn dự án mới nhất nếu có
  useEffect(() => {
    if (urlSlug && urlSlug !== selectedSlug) {
      setSelectedSlug(urlSlug);
      return;
    }
    const items = listQuery.data?.items ?? [];
    if (!urlSlug && !selectedSlug && items.length > 0) {
      const firstSlug = items[0].slug;
      setSelectedSlug(firstSlug);
      setSearchParams({ slug: firstSlug }, { replace: true });
    }
  }, [urlSlug, selectedSlug, listQuery.data, setSearchParams]);

  const detailQuery = useQuery({
    queryKey: ['viralls-project', selectedSlug],
    queryFn: () => api.getVirallsProject(selectedSlug),
    enabled: Boolean(selectedSlug),
  });

  useEffect(() => {
    const p = detailQuery.data?.project;
    if (!p) {
      if (!selectedSlug) {
        setDraft(null);
        setSelectedBeatId(null);
        setEditRefUrlsText('');
        setDirty(false);
      }
      return;
    }
    setDraft(p);
    setEditRefUrlsText((p.source.reference_urls ?? []).join('\n'));
    setDirty(false);
    setSelectedBeatId((prev) =>
      prev && p.beats.some((b) => b.id === prev) ? prev : (p.beats[0]?.id ?? null),
    );
    if (detailQuery.data?.urls?.final) {
      setVideoMode('final');
    } else if (detailQuery.data?.urls?.preview) {
      setVideoMode('preview');
    }
  }, [detailQuery.data, selectedSlug]);

  // Theo dõi job hoàn tất qua RenderJobProvider (0 EventSource cục bộ)
  useEffect(() => {
    const fin = renderStatus.finished;
    if (!fin || fin.engine !== 'viralls') return;
    if (handledJobIdsRef.current.has(fin.id)) return;
    handledJobIdsRef.current.add(fin.id);

    if (fin.status !== 'done') return;
    const jobSlug = fin.slug || fin.project;
    if (fin.kind === 'viralls_create' && jobSlug) {
      setSelectedSlug(jobSlug);
      setSearchParams({ slug: jobSlug }, { replace: true });
      setRightTab('focus');
    } else if (fin.kind === 'viralls_render' && jobSlug) {
      setSelectedSlug(jobSlug);
      setVideoMode(fin.mode === 'preview' ? 'preview' : 'final');
      setRightTab('video');
    }
    void queryClient.invalidateQueries({ queryKey: ['viralls-projects'] });
    if (jobSlug) {
      void queryClient.invalidateQueries({ queryKey: ['viralls-project', jobSlug] });
    }
  }, [renderStatus.finished, queryClient, setSearchParams]);

  const voiceOptions = useMemo(() => {
    const raw = voicesQuery.data?.voices ?? [];
    if (raw.length === 0) {
      return [
        { value: 'adam_bua', label: 'Adam Bua (Mặc định)' },
        { value: 'binh_nam', label: 'Bình (Nam)' },
        { value: 'ly_nu', label: 'Ly (Nữ)' },
      ];
    }
    return raw.map((v) => ({ value: v.id, label: v.label }));
  }, [voicesQuery.data]);

  const musicTracks = useMemo(() => musicQuery.data ?? [], [musicQuery.data]);

  const bgmSelectOptions = useMemo(
    () => [
      { value: 'auto', label: T.bgmAutoOption },
      ...musicTracks.map((m) => ({
        value: m.file,
        label: m.moods?.length ? `${m.title} · ${m.moods.slice(0, 2).join(', ')}` : m.title,
      })),
      { value: 'none', label: T.bgmNoneOption },
    ],
    [T.bgmAutoOption, T.bgmNoneOption, musicTracks],
  );

  const stopBgmPreview = () => {
    const el = bgmAudioRef.current;
    if (el) {
      el.pause();
      el.removeAttribute('src');
      el.load();
    }
    setBgmPlaying(false);
  };

  useEffect(() => () => stopBgmPreview(), []);

  const toggleBgmPreview = (trackFile: string) => {
    const el = bgmAudioRef.current;
    if (!el) return;
    if (bgmPlaying) {
      stopBgmPreview();
      return;
    }
    const found = musicTracks.find((m) => m.file === trackFile || m.id === trackFile);
    if (!found) return;
    el.src = api.libraryMusicUrl(found.id);
    setBgmPlaying(true);
    void el.play().catch(() => setBgmPlaying(false));
  };

  const radarMut = useMutation({
    mutationFn: (q: string) => api.virallsRadar(q),
    onSuccess: (res) => {
      setRadarCandidates(res.items ?? []);
    },
    onError: (err) => toast.error(err),
  });

  const createMut = useMutation({
    mutationFn: () => {
      const refs = parseRefUrlsText(createRefUrlsText);
      const isTopic = sourceTab === 'topic';
      return api.createVirallsProject({
        mode: isTopic ? 'topic_chat' : 'guided_link',
        url: isTopic ? '' : sourceUrl.trim(),
        topic_prompt: isTopic ? topicPrompt.trim() : '',
        story_angle: isTopic ? '' : storyAngle.trim(),
        frame_layout: createFrameLayout,
        narrative_tone: createTone,
        narrative_mode: createNarrativeMode,
        voice_id: createVoiceId,
        context_notes: createContextNotes.trim(),
        reference_urls: refs,
        callout_reveal_mode: 'off',
        mute_source_on_vo: true,
        target_duration_preset: createDurationPreset,
        director_model: createDirectorModel,
      });
    },
    onSuccess: (res) => {
      renderStatus.attachJob({
        jobId: res.job_id,
        slug: res.slug,
        kind: 'viralls_create',
        engine: 'viralls',
        title: res.slug,
        route: `/viralls?slug=${encodeURIComponent(res.slug)}`,
        progress: 3,
        stage: 'Tải nguồn',
        message: T.job.queuedCreate,
      });
    },
    onError: (err) => toast.error(err),
  });

  const applyDetailPayload = (res: VirallsProjectDetail) => {
    queryClient.setQueryData(['viralls-project', res.project.slug], res);
    setDraft(res.project);
    setEditRefUrlsText((res.project.source.reference_urls ?? []).join('\n'));
    setDirty(false);
    void queryClient.invalidateQueries({ queryKey: ['viralls-projects'] });
  };

  const regenScriptMut = useMutation({
    mutationFn: () => {
      if (!draft) throw new Error('Chưa chọn dự án');
      return api.regenerateVirallsScript(draft.slug, {
        narrative_tone: draft.style.narrative_tone,
        narrative_mode:
          draft.style.narrative_mode ??
          (draft.style.narrative_tone === 'myth_reveal' ? 'truth_decode' : 'plot_twist_misdirect'),
        context_notes: (draft.source.context_notes ?? '').trim(),
        reference_urls: parseRefUrlsText(editRefUrlsText),
        callout_reveal_mode: draft.style.callout_reveal_mode ?? 'tease_then_reveal',
        mute_source_on_vo: draft.style.mute_source_on_vo ?? true,
        target_duration_preset: draft.style.target_duration_preset ?? 'standard_65s',
        director_model: draft.style.director_model ?? 'gemini-3.5-flash-lite',
      });
    },
    onSuccess: (res) => {
      applyDetailPayload(res);
      if (res.project.script_meta?.used_fallback) {
        toast.error(new Error(res.project.script_meta.fallback_reason || T.fallbackBannerTitle));
      } else {
        toast.info(T.regenScriptOk);
      }
    },
    onError: (err) => toast.error(err),
  });

  const saveMut = useMutation({
    mutationFn: (proj: VirallsProject) =>
      api.saveVirallsProject(proj.slug, {
        source: proj.source,
        style: proj.style,
        thumbnail: proj.thumbnail,
        beats: proj.beats,
        publish_draft: proj.publish_draft,
      }),
    onSuccess: (res) => {
      applyDetailPayload(res);
      toast.info(T.savedOk);
    },
    onError: (err) => toast.error(err),
  });

  const unblockShotsMut = useMutation({
    mutationFn: () => {
      if (!draft) throw new Error('Chưa chọn dự án');
      return api.saveVirallsProject(draft.slug, {
        source: { ...draft.source, banned_shot_ids: [] },
      });
    },
    onSuccess: (res) => {
      queryClient.setQueryData(['viralls-project', res.project.slug], res);
      setDraft((prev) => (prev ? { ...prev, source: res.project.source } : res.project));
      setPreflightReport(null);
      void queryClient.invalidateQueries({ queryKey: ['viralls-projects'] });
      toast.info(T.unblockShotsOk);
    },
    onError: (err) => toast.error(err),
  });

  const preflightMut = useMutation({
    mutationFn: async () => {
      if (!draft) throw new Error('Chưa chọn dự án');
      if (dirty) {
        await api.saveVirallsProject(draft.slug, {
          source: draft.source,
          style: draft.style,
          thumbnail: draft.thumbnail,
          beats: draft.beats,
        });
        setDirty(false);
      }
      return api.runVirallsPreflight(draft.slug);
    },
    onSuccess: (rep) => {
      setPreflightReport(rep);
      setRightTab('storyboard');
      if (draft) {
        void queryClient.invalidateQueries({ queryKey: ['viralls-project', draft.slug] });
      }
      if (rep.ok) toast.info(T.preflightOk);
      else toast.error(new Error(T.preflightHasErrors));
    },
    onError: (err) => toast.error(err),
  });

  const packagingMut = useMutation({
    mutationFn: () => {
      if (!draft) throw new Error('Chưa chọn dự án');
      return api.regenerateVirallsPackaging(draft.slug, {
        hook_text: draft.thumbnail.hook_text,
        preset: draft.thumbnail.preset,
        hero_beat_id: draft.thumbnail.hero_beat_id,
        focus_xy: draft.thumbnail.focus_xy,
        regen_publish_kit: true,
        regen_thumbnails: true,
      });
    },
    onSuccess: (res) => {
      applyDetailPayload(res);
      toast.info('Đã tạo lại Thumbnail Pro & Publish Kit');
    },
    onError: (err) => toast.error(err),
  });

  const renderMut = useMutation({
    mutationFn: async (mode: 'preview' | 'final') => {
      if (!draft) throw new Error('Chưa chọn dự án');
      if (!draft.style.credit_label.trim()) {
        throw new Error(T.creditRequiredError);
      }
      if (dirty) {
        const saved = await api.saveVirallsProject(draft.slug, {
          source: draft.source,
          style: draft.style,
          thumbnail: draft.thumbnail,
          beats: draft.beats,
        });
        applyDetailPayload(saved);
      }
      return api.renderVirallsProject(draft.slug, {
        mode,
        generate_packaging: true,
      });
    },
    onSuccess: (res) => {
      const label = draft?.style.headline_text || draft?.source.original_title || res.slug;
      renderStatus.attachJob({
        jobId: res.job_id,
        slug: res.slug,
        kind: 'viralls_render',
        engine: 'viralls',
        title: label,
        route: `/viralls?slug=${encodeURIComponent(res.slug)}`,
        preview: res.mode === 'preview',
        progress: 2,
        stage: 'TTS',
        message: T.job.queuedRender,
      });
    },
    onError: (err) => toast.error(err),
  });

  const deleteMut = useMutation({
    mutationFn: (slug: string) => api.deleteVirallsProject(slug),
    onSuccess: (_res, deletedSlug) => {
      setConfirmDeleteOpen(false);
      void queryClient.invalidateQueries({ queryKey: ['viralls-projects'] });
      queryClient.removeQueries({ queryKey: ['viralls-project', deletedSlug] });
      setDraft(null);
      setSelectedSlug('');
      setSearchParams({}, { replace: true });
      toast.info(`Đã xóa dự án "${deletedSlug}"`);
    },
    onError: (err) => {
      setConfirmDeleteOpen(false);
      toast.error(err);
    },
  });

  const selectedBeat: VirallsBeat | null = useMemo(() => {
    if (!draft || draft.beats.length === 0) return null;
    return draft.beats.find((b) => b.id === selectedBeatId) ?? draft.beats[0];
  }, [draft, selectedBeatId]);

  const updateDraft = (updater: (prev: VirallsProject) => VirallsProject) => {
    setDraft((prev) => {
      if (!prev) return prev;
      setDirty(true);
      return updater(prev);
    });
  };

  const handleUpdateBeat = (beatId: string, patch: Partial<VirallsBeat>) => {
    updateDraft((prev) => ({
      ...prev,
      beats: prev.beats.map((b) => (b.id === beatId ? { ...b, ...patch } : b)),
    }));
  };

  const handleFocusChange = (nextFocus: [number, number]) => {
    if (!selectedBeat) return;
    updateDraft((prev) => ({
      ...prev,
      beats: prev.beats.map((b) => (b.id === selectedBeat.id ? { ...b, focus_xy: nextFocus } : b)),
      thumbnail:
        prev.thumbnail.hero_beat_id === selectedBeat.id
          ? { ...prev.thumbnail, focus_xy: nextFocus }
          : prev.thumbnail,
    }));
  };

  const handleCopyPublishKit = async () => {
    if (!draft) return;
    const pkg = detailQuery.data?.packaging;
    const rawTxt = pkg?.publish_txt?.trim();
    const fallbackTitles = pkg?.publish_kit?.titles ?? [];
    const textToCopy =
      rawTxt ||
      [
        fallbackTitles[0] || draft.style.headline_text || draft.slug,
        '',
        draft.style.credit_label,
        draft.source.url ? `Source URL: ${draft.source.url}` : '',
      ]
        .filter(Boolean)
        .join('\n');

    try {
      await navigator.clipboard.writeText(textToCopy);
      toast.info(T.copiedPublishKit);
    } catch (err) {
      toast.error(err);
    }
  };

  const handleSelectProject = (val: string) => {
    if (val === NEW_PROJECT_OPT) {
      setSelectedSlug('');
      setDraft(null);
      setSelectedBeatId(null);
      setPreflightReport(null);
      setDirty(false);
      setSearchParams({}, { replace: true });
      return;
    }
    setSelectedSlug(val);
    setPreflightReport(null);
    setSearchParams({ slug: val }, { replace: true });
  };

  const handlePickCandidate = (cand: VirallsCandidate) => {
    setSourceUrl(cand.url);
    setSourceTab('link');
  };

  const isVirallsRendering =
    renderStatus.running && renderStatus.engine === 'viralls' && renderStatus.slug === selectedSlug;
  const creditEmpty = Boolean(draft && !draft.style.credit_label.trim());

  const projectOptions = useMemo(() => {
    const rows = (listQuery.data?.items ?? []).map((item) => ({
      value: item.slug,
      label: item.title || item.slug,
      description: `${item.beat_count} beat · ${item.credit_label}`,
    }));
    return [{ value: NEW_PROJECT_OPT, label: T.newProjectOption }, ...rows];
  }, [listQuery.data, T.newProjectOption]);

  const activeFrameUrl = useMemo(() => {
    if (!draft || !selectedBeat) return null;
    const version = `${selectedBeat.src_start}-${selectedBeat.src_end}-${draft.updated_at}`;
    return api.virallsBeatFrameUrl(draft.slug, selectedBeat.id, version);
  }, [draft, selectedBeat]);

  const packaging = detailQuery.data?.packaging;
  const urls = detailQuery.data?.urls;
  const storyboardUrl =
    preflightReport?.storyboard_url || urls?.preflight || (urls?.contact_sheet ?? null);
  const activeVideoUrl =
    videoMode === 'preview'
      ? (urls?.preview ?? urls?.final ?? null)
      : (urls?.final ?? urls?.preview ?? null);

  return (
    <div className="min-h-screen bg-bg text-text">
      <StudioTopBar
        engineBadge={T.pageTitle}
        title={draft?.style.headline_text || draft?.source.original_title || undefined}
        savedText={draft ? (dirty ? 'Chưa lưu' : 'Đã lưu') : ''}
        projectSelector={
          <StudioSelect
            aria-label={T.projectSelectLabel}
            variant="compact"
            value={selectedSlug || NEW_PROJECT_OPT}
            onChange={handleSelectProject}
            options={projectOptions}
            className="w-full"
          />
        }
        projectMenuItems={
          draft
            ? [
                {
                  key: 'delete',
                  label: vi.studioShell.deleteProject,
                  danger: true,
                  onSelect: () => setConfirmDeleteOpen(true),
                },
              ]
            : undefined
        }
        exportProps={{
          subscribeGlobalProgress: true,
          outroEnabled: draft?.style.include_outro ?? true,
          onOutroChange: (enabled) =>
            updateDraft((prev) => ({
              ...prev,
              style: { ...prev.style, include_outro: enabled },
            })),
          extraSettings: draft ? (
            <div className="flex items-center justify-between gap-3 rounded-inner border border-line bg-soft px-3 py-2">
              <div className="min-w-0">
                <p className="text-tiny font-bold text-text">{T.autoCleanupLabel}</p>
                <p className="text-[11px] text-muted">{T.autoCleanupDesc}</p>
              </div>
              <Switch
                checked={draft.source.auto_cleanup_source}
                onChange={(checked) =>
                  updateDraft((prev) => ({
                    ...prev,
                    source: { ...prev.source, auto_cleanup_source: checked },
                  }))
                }
                label={T.autoCleanupLabel}
                disabled={isVirallsRendering || renderMut.isPending}
              />
            </div>
          ) : undefined,
          previewLabel: T.exportPreviewBtn,
          finalLabel: T.exportFinalBtn,
          onExportPreview: () => renderMut.mutate('preview'),
          onExportFinal: () => renderMut.mutate('final'),
          disabled: !draft || draft.beats.length === 0 || creditEmpty,
          isSubmitting: renderMut.isPending,
          isRendering: isVirallsRendering,
          onCancelRender: () => void renderStatus.cancel(),
        }}
      />

      <main className="w-full max-w-full px-6 py-7 lg:px-8">
        <div className="grid grid-cols-1 gap-6 xl:grid-cols-[minmax(0,1fr)_380px]">
          {/* CỘT TRÁI: NHẬP NGUỒN, BEAT EDITOR, PACKAGING */}
          <div className="min-w-0 space-y-6">
            {/* 1. Nhập nguồn & Radar kênh */}
            <Card className="space-y-4">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <h2 className="text-title font-extrabold text-text">{T.sourceSectionTitle}</h2>
                <SegmentedControl
                  aria-label={T.sourceSectionTitle}
                  roleMode="tab"
                  value={sourceTab}
                  onChange={setSourceTab}
                  options={[
                    { value: 'topic', label: T.sourceTabTopic },
                    { value: 'link', label: T.sourceTabLink },
                    { value: 'radar', label: T.sourceTabRadar },
                  ]}
                />
              </div>

              {sourceTab === 'radar' ? (
                <RadarPanel
                  busy={radarMut.isPending}
                  error={radarMut.error}
                  candidates={radarCandidates}
                  onScan={(q) => radarMut.mutate(q)}
                  onSelectCandidate={handlePickCandidate}
                />
              ) : (
                <div className="space-y-3">
                  {sourceTab === 'topic' ? (
                    <Textarea
                      label={T.topicPromptLabel}
                      placeholder={T.topicPromptPlaceholder}
                      rows={2}
                      value={topicPrompt}
                      onChange={(e) => setTopicPrompt(e.target.value)}
                    />
                  ) : (
                    <>
                      <Input
                        label={T.urlLabel}
                        placeholder={T.urlPlaceholder}
                        value={sourceUrl}
                        onChange={(e) => setSourceUrl(e.target.value)}
                      />
                      <Input
                        label={T.storyAngleLabel}
                        placeholder={T.storyAnglePlaceholder}
                        value={storyAngle}
                        onChange={(e) => setStoryAngle(e.target.value)}
                      />
                    </>
                  )}

                  <div className="grid grid-cols-1 gap-3 md:grid-cols-2 lg:grid-cols-4">
                    <div className="space-y-1">
                      <span className="block text-tiny font-bold text-muted">
                        {T.frameLayoutLabel}
                      </span>
                      <SegmentedControl
                        aria-label={T.frameLayoutLabel}
                        fullWidth
                        value={createFrameLayout}
                        onChange={setCreateFrameLayout}
                        options={[
                          { value: 'smart_blur', label: T.frameSmartBlur },
                          { value: 'headline_frame', label: T.frameHeadline },
                        ]}
                      />
                    </div>

                    <StudioSelect
                      label={T.toneLabel}
                      value={createTone}
                      onChange={(v) => {
                        const nextTone = v as VirallsNarrativeTone;
                        setCreateTone(nextTone);
                        setCreateNarrativeMode(
                          nextTone === 'myth_reveal' ? 'truth_decode' : 'plot_twist_misdirect',
                        );
                      }}
                      options={[
                        { value: 'shock_twist', label: T.tones.shock_twist },
                        { value: 'myth_reveal', label: T.tones.myth_reveal },
                        { value: 'dramatic_narration', label: T.tones.dramatic_narration },
                      ]}
                    />

                    <StudioSelect
                      label={T.narrativeModeLabel}
                      value={createNarrativeMode}
                      onChange={(v) => setCreateNarrativeMode(v as VirallsNarrativeMode)}
                      options={[
                        {
                          value: 'plot_twist_misdirect',
                          label: T.narrativeModes.plot_twist_misdirect,
                        },
                        { value: 'truth_decode', label: T.narrativeModes.truth_decode },
                      ]}
                    />

                    <StudioSelect
                      label={T.voiceLabel}
                      value={createVoiceId}
                      onChange={setCreateVoiceId}
                      options={voiceOptions}
                    />

                    <StudioSelect
                      label={T.directorModelLabel}
                      value={createDirectorModel}
                      onChange={(v) => setCreateDirectorModel(v as VirallsDirectorModel)}
                      options={[
                        { value: 'gemini-3.6-flash', label: T.directorModels['gemini-3.6-flash'] },
                        {
                          value: 'gemini-3.5-flash-lite',
                          label: T.directorModels['gemini-3.5-flash-lite'],
                        },
                        {
                          value: 'gemini-3.1-flash-lite',
                          label: T.directorModels['gemini-3.1-flash-lite'],
                        },
                      ]}
                    />
                  </div>

                  <div className="space-y-1.5 rounded-inner border border-line bg-soft px-3 py-2">
                    <span className="block text-tiny font-bold text-muted">
                      {T.durationPresetLabel}
                    </span>
                    <div className="flex flex-wrap gap-1.5">
                      {DURATION_PRESET_OPTIONS.map((opt) => {
                        const active = createDurationPreset === opt.id;
                        return (
                          <button
                            key={opt.id}
                            type="button"
                            aria-pressed={active}
                            onClick={() => setCreateDurationPreset(opt.id)}
                            className={cx(
                              'ui-chip ui-chip-sm',
                              active && '!bg-primary !text-on-primary',
                            )}
                          >
                            {opt.label}
                          </button>
                        );
                      })}
                    </div>
                  </div>

                  <div className="rounded-inner border border-line bg-soft px-3 py-2">
                    <button
                      type="button"
                      aria-expanded={createContextOpen}
                      onClick={() => setCreateContextOpen((v) => !v)}
                      className="flex w-full items-center justify-between text-left text-tiny font-bold text-text"
                    >
                      <span>{T.contextToggle}</span>
                      <span className="text-muted">{createContextOpen ? '▲' : '▼'}</span>
                    </button>
                    {createContextOpen && (
                      <div className="mt-3 space-y-2.5">
                        <Textarea
                          label={T.contextNotesLabel}
                          placeholder={T.contextNotesPlaceholder}
                          rows={2}
                          value={createContextNotes}
                          onChange={(e) => setCreateContextNotes(e.target.value)}
                        />
                        <Textarea
                          label={T.refUrlsLabel}
                          placeholder={T.refUrlsPlaceholder}
                          rows={2}
                          value={createRefUrlsText}
                          onChange={(e) => setCreateRefUrlsText(e.target.value)}
                        />
                      </div>
                    )}
                  </div>

                  <div className="flex items-center justify-end pt-1">
                    <Button
                      tone="brand"
                      size="md"
                      icon={<SparklesIcon size={16} />}
                      busy={createMut.isPending}
                      disabled={
                        (sourceTab === 'topic' ? !topicPrompt.trim() : !sourceUrl.trim()) ||
                        createMut.isPending
                      }
                      onClick={() => createMut.mutate()}
                    >
                      {sourceTab === 'topic' ? T.analyzeTopicBtn : T.analyzeBtn}
                    </Button>
                  </div>
                </div>
              )}
            </Card>

            {detailQuery.error && <ErrorNote error={detailQuery.error} />}

            {/* 2. Cấu hình & Danh sách Beat */}
            {draft && (
              <Card className="space-y-4">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div className="flex flex-wrap items-center gap-2">
                    <h2 className="text-title font-extrabold text-text">{T.configSectionTitle}</h2>
                    <Badge tone="viralls">{draft.beats.length} beat</Badge>
                    {(draft.source.selected_segments?.length ?? 0) > 1 && (
                      <Badge tone="neutral" data-testid="viralls-segments-badge">
                        {T.extractedSegmentsBadge(
                          draft.source.selected_segments!.length,
                          formatMmss(
                            draft.source.original_duration_sec || draft.source.duration_sec,
                          ),
                        )}
                      </Badge>
                    )}
                    {draft.source.selected_story_chapter && (
                      <Badge tone="neutral" data-testid="viralls-chapter-badge">
                        {T.selectedChapterBadge(draft.source.selected_story_chapter)}
                      </Badge>
                    )}
                    {(draft.source.banned_shot_ids?.length ?? 0) > 0 && (
                      <span
                        data-testid="viralls-banned-shots-bar"
                        className="inline-flex items-center gap-1.5"
                      >
                        <Badge tone="neutral">
                          {T.bannedShotsBadge(draft.source.banned_shot_ids!.length)}
                        </Badge>
                        <Button
                          tone="soft"
                          size="sm"
                          busy={unblockShotsMut.isPending}
                          disabled={unblockShotsMut.isPending}
                          onClick={() => unblockShotsMut.mutate()}
                        >
                          {T.unblockShotsBtn}
                        </Button>
                      </span>
                    )}
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    <Button
                      tone="soft"
                      size="sm"
                      busy={preflightMut.isPending}
                      onClick={() => preflightMut.mutate()}
                    >
                      {T.preflightBtn}
                    </Button>
                    <Button
                      tone="ink"
                      size="sm"
                      busy={saveMut.isPending}
                      disabled={creditEmpty || saveMut.isPending}
                      onClick={() => saveMut.mutate(draft)}
                    >
                      {T.saveBtn}
                    </Button>
                  </div>
                </div>

                <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                  <Input
                    label={T.creditLabel}
                    placeholder={T.creditPlaceholder}
                    value={draft.style.credit_label}
                    error={creditEmpty ? T.creditRequiredError : undefined}
                    onChange={(e) =>
                      updateDraft((prev) => ({
                        ...prev,
                        style: { ...prev.style, credit_label: e.target.value },
                      }))
                    }
                  />
                  <Input
                    label={T.headlineLabel}
                    placeholder={T.headlinePlaceholder}
                    limit={55}
                    value={draft.style.headline_text}
                    onChange={(e) =>
                      updateDraft((prev) => ({
                        ...prev,
                        style: { ...prev.style, headline_text: e.target.value },
                      }))
                    }
                  />
                </div>

                <div className="grid grid-cols-1 gap-3 md:grid-cols-3">
                  <div className="space-y-1">
                    <span className="block text-tiny font-bold text-muted">
                      {T.frameLayoutLabel}
                    </span>
                    <SegmentedControl
                      aria-label="Kiểu khung dự án"
                      fullWidth
                      value={draft.style.frame_layout}
                      onChange={(layout) =>
                        updateDraft((prev) => ({
                          ...prev,
                          style: { ...prev.style, frame_layout: layout },
                        }))
                      }
                      options={[
                        { value: 'smart_blur', label: T.frameSmartBlur },
                        { value: 'headline_frame', label: T.frameHeadline },
                      ]}
                    />
                  </div>

                  <StudioSelect
                    label={T.voiceLabel}
                    value={draft.style.voice_id}
                    onChange={(voice_id) =>
                      updateDraft((prev) => ({
                        ...prev,
                        style: { ...prev.style, voice_id },
                      }))
                    }
                    options={voiceOptions}
                  />

                  <StudioSelect
                    label="Mô hình AI đạo diễn dự án"
                    value={draft.style.director_model ?? 'gemini-3.5-flash-lite'}
                    onChange={(v) =>
                      updateDraft((prev) => ({
                        ...prev,
                        style: { ...prev.style, director_model: v as VirallsDirectorModel },
                      }))
                    }
                    options={[
                      { value: 'gemini-3.6-flash', label: T.directorModels['gemini-3.6-flash'] },
                      {
                        value: 'gemini-3.5-flash-lite',
                        label: T.directorModels['gemini-3.5-flash-lite'],
                      },
                      {
                        value: 'gemini-3.1-flash-lite',
                        label: T.directorModels['gemini-3.1-flash-lite'],
                      },
                    ]}
                  />

                  <StudioSelect
                    label="Luồng kịch bản dự án"
                    value={
                      draft.style.narrative_mode ??
                      (draft.style.narrative_tone === 'myth_reveal'
                        ? 'truth_decode'
                        : 'plot_twist_misdirect')
                    }
                    onChange={(v) =>
                      updateDraft((prev) => ({
                        ...prev,
                        style: { ...prev.style, narrative_mode: v as VirallsNarrativeMode },
                      }))
                    }
                    options={[
                      {
                        value: 'plot_twist_misdirect',
                        label: T.narrativeModes.plot_twist_misdirect,
                      },
                      { value: 'truth_decode', label: T.narrativeModes.truth_decode },
                    ]}
                  />
                </div>

                <div className="flex flex-wrap items-end gap-2">
                  <div className="min-w-[220px] flex-1">
                    <StudioSelect
                      label={T.bgmLabel}
                      value={draft.style.bgm_track ?? 'auto'}
                      onChange={(bgm_track) => {
                        stopBgmPreview();
                        updateDraft((prev) => ({
                          ...prev,
                          style: { ...prev.style, bgm_track },
                        }));
                      }}
                      options={bgmSelectOptions}
                    />
                  </div>
                  <Button
                    tone="soft"
                    size="sm"
                    disabled={
                      (draft.style.bgm_track ?? 'auto') === 'auto' ||
                      (draft.style.bgm_track ?? 'auto') === 'none'
                    }
                    onClick={() => toggleBgmPreview(draft.style.bgm_track ?? 'auto')}
                  >
                    {bgmPlaying ? T.bgmStopBtn : T.bgmPreviewBtn}
                  </Button>
                  <audio
                    ref={bgmAudioRef}
                    preload="none"
                    onEnded={() => setBgmPlaying(false)}
                    className="hidden"
                  />
                </div>

                {draft.script_meta?.used_fallback && (
                  <div
                    role="alert"
                    data-testid="viralls-fallback-banner"
                    className="flex flex-wrap items-center justify-between gap-3 rounded-inner border-2 border-red-400 bg-red-50 px-3.5 py-2.5 text-red-900"
                  >
                    <div className="min-w-0 flex-1 space-y-0.5">
                      <p className="text-small font-extrabold">{T.fallbackBannerTitle}</p>
                      {draft.script_meta.fallback_reason && (
                        <p className="text-tiny text-red-800">
                          {T.fallbackBannerReasonPrefix} {draft.script_meta.fallback_reason}
                        </p>
                      )}
                    </div>
                    <Button
                      tone="danger"
                      size="sm"
                      icon={<SparklesIcon size={14} />}
                      busy={regenScriptMut.isPending}
                      disabled={regenScriptMut.isPending}
                      onClick={() => regenScriptMut.mutate()}
                    >
                      {T.regenScriptAiBtn}
                    </Button>
                  </div>
                )}

                <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                  <div className="flex items-center justify-between gap-3 rounded-inner border border-line bg-soft px-3 py-2">
                    <div className="min-w-0">
                      <p className="text-tiny font-bold text-text">{T.muteSourceOnVoLabel}</p>
                      <p className="text-[11px] text-muted">{T.muteSourceOnVoDesc}</p>
                    </div>
                    <Switch
                      checked={draft.style.mute_source_on_vo ?? true}
                      onChange={(checked) =>
                        updateDraft((prev) => ({
                          ...prev,
                          style: { ...prev.style, mute_source_on_vo: checked },
                        }))
                      }
                      label={T.muteSourceOnVoLabel}
                    />
                  </div>

                  <div className="space-y-1.5 rounded-inner border border-line bg-soft px-3 py-2">
                    <span className="block text-tiny font-bold text-muted">
                      {T.calloutRevealLabel}
                    </span>
                    <div className="flex flex-wrap gap-1.5">
                      {CALLOUT_MODE_OPTIONS.map((opt) => {
                        const active = (draft.style.callout_reveal_mode ?? 'off') === opt.id;
                        return (
                          <button
                            key={opt.id}
                            type="button"
                            aria-pressed={active}
                            onClick={() =>
                              updateDraft((prev) => ({
                                ...prev,
                                style: { ...prev.style, callout_reveal_mode: opt.id },
                              }))
                            }
                            className={cx(
                              'ui-chip ui-chip-sm',
                              active && '!bg-primary !text-on-primary',
                            )}
                          >
                            {opt.label}
                          </button>
                        );
                      })}
                    </div>
                  </div>
                </div>

                <div className="space-y-1.5 rounded-inner border border-line bg-soft px-3 py-2">
                  <span className="block text-tiny font-bold text-muted">
                    {T.durationPresetLabel}
                  </span>
                  <div className="flex flex-wrap gap-1.5">
                    {DURATION_PRESET_OPTIONS.map((opt) => {
                      const active =
                        (draft.style.target_duration_preset ?? 'standard_65s') === opt.id;
                      return (
                        <button
                          key={opt.id}
                          type="button"
                          aria-pressed={active}
                          onClick={() =>
                            updateDraft((prev) => ({
                              ...prev,
                              style: { ...prev.style, target_duration_preset: opt.id },
                            }))
                          }
                          className={cx(
                            'ui-chip ui-chip-sm',
                            active && '!bg-primary !text-on-primary',
                          )}
                        >
                          {opt.label}
                        </button>
                      );
                    })}
                  </div>
                </div>

                <div className="rounded-inner border border-line bg-soft px-3 py-2">
                  <button
                    type="button"
                    aria-expanded={editContextOpen}
                    onClick={() => setEditContextOpen((v) => !v)}
                    className="flex w-full items-center justify-between text-left text-tiny font-bold text-text"
                  >
                    <span>{T.contextToggle}</span>
                    <span className="text-muted">{editContextOpen ? '▲' : '▼'}</span>
                  </button>
                  {editContextOpen && (
                    <div className="mt-3 space-y-2.5">
                      <Textarea
                        label={T.contextNotesLabel}
                        placeholder={T.contextNotesPlaceholder}
                        rows={2}
                        value={draft.source.context_notes ?? ''}
                        onChange={(e) =>
                          updateDraft((prev) => ({
                            ...prev,
                            source: { ...prev.source, context_notes: e.target.value },
                          }))
                        }
                      />
                      <Textarea
                        label={T.refUrlsLabel}
                        placeholder={T.refUrlsPlaceholder}
                        rows={2}
                        value={editRefUrlsText}
                        onChange={(e) => {
                          const raw = e.target.value;
                          setEditRefUrlsText(raw);
                          updateDraft((prev) => ({
                            ...prev,
                            source: {
                              ...prev.source,
                              reference_urls: parseRefUrlsText(raw),
                            },
                          }));
                        }}
                      />
                      <div className="flex items-center justify-end">
                        <Button
                          tone="brand"
                          size="sm"
                          icon={<SparklesIcon size={14} />}
                          busy={regenScriptMut.isPending}
                          disabled={regenScriptMut.isPending}
                          onClick={() => regenScriptMut.mutate()}
                        >
                          {T.regenScriptBtn}
                        </Button>
                      </div>
                    </div>
                  )}
                </div>

                <BeatEditorList
                  beats={draft.beats}
                  selectedBeatId={selectedBeat?.id ?? null}
                  heroBeatId={draft.thumbnail.hero_beat_id}
                  onSelectBeat={(id) => {
                    setSelectedBeatId(id);
                    setRightTab('focus');
                  }}
                  onUpdateBeat={handleUpdateBeat}
                  onSetHeroBeat={(hero_beat_id) =>
                    updateDraft((prev) => {
                      const target = prev.beats.find((b) => b.id === hero_beat_id);
                      return {
                        ...prev,
                        thumbnail: {
                          ...prev.thumbnail,
                          hero_beat_id,
                          focus_xy: target ? target.focus_xy : prev.thumbnail.focus_xy,
                        },
                      };
                    })
                  }
                />
              </Card>
            )}

            {/* 3. Đóng gói Xuất kênh (Publish Kit & Bìa 9:16 + 3:2) */}
            {draft && (
              <Card className="space-y-4">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <h2 className="text-title font-extrabold text-text">{T.packagingSectionTitle}</h2>
                  <Button
                    tone="ink"
                    size="sm"
                    icon={<CopyIcon size={14} />}
                    onClick={() => void handleCopyPublishKit()}
                  >
                    {T.copyPublishKitBtn}
                  </Button>
                </div>

                {packaging?.publish_kit?.titles && packaging.publish_kit.titles.length > 0 && (
                  <div className="space-y-1.5">
                    <span className="block text-tiny font-bold text-muted">{T.titlesLabel}</span>
                    <ul className="space-y-1.5">
                      {packaging.publish_kit.titles.slice(0, 3).map((titleLine, idx) => (
                        <li
                          key={idx}
                          className="flex items-center gap-2 rounded-inner border border-line bg-soft px-3 py-2 text-small font-semibold text-text"
                        >
                          <Badge tone="viralls">{['A', 'B', 'C'][idx] || idx + 1}</Badge>
                          <span className="min-w-0 flex-1">{titleLine}</span>
                        </li>
                      ))}
                    </ul>
                  </div>
                )}

                <div className="grid grid-cols-1 gap-3 md:grid-cols-[1fr_auto] md:items-end">
                  <Input
                    label={T.hookLabel}
                    placeholder={T.hookPlaceholder}
                    value={draft.thumbnail.hook_text}
                    onChange={(e) =>
                      updateDraft((prev) => ({
                        ...prev,
                        thumbnail: { ...prev.thumbnail, hook_text: e.target.value },
                      }))
                    }
                  />
                  <Button
                    tone="brand"
                    size="md"
                    busy={packagingMut.isPending}
                    disabled={packagingMut.isPending}
                    onClick={() => packagingMut.mutate()}
                  >
                    {T.regenThumbBtn}
                  </Button>
                </div>

                <div className="space-y-1.5">
                  <span className="block text-tiny font-bold text-muted">{T.presetLabel}</span>
                  <div className="flex flex-wrap gap-2">
                    {PRESET_OPTIONS.map((p) => {
                      const active = draft.thumbnail.preset === p.id;
                      return (
                        <button
                          key={p.id}
                          type="button"
                          aria-pressed={active}
                          onClick={() =>
                            updateDraft((prev) => ({
                              ...prev,
                              thumbnail: { ...prev.thumbnail, preset: p.id },
                            }))
                          }
                          className={cx('ui-chip', active && '!bg-primary !text-on-primary')}
                        >
                          {p.label}
                        </button>
                      );
                    })}
                  </div>
                </div>

                {(packaging?.cover_9x16_url || packaging?.youtube_3x2_url) && (
                  <div className="grid grid-cols-1 gap-4 pt-1 sm:grid-cols-2">
                    {packaging.cover_9x16_url && (
                      <div className="space-y-2 rounded-inner border border-line bg-soft p-3">
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-tiny font-bold text-text">{T.cover9x16Label}</span>
                          <a
                            href={packaging.cover_9x16_url}
                            download={`${draft.slug}-cover-9x16.jpg`}
                            className="inline-flex items-center gap-1 text-tiny font-bold text-brand hover:underline"
                          >
                            <DownloadIcon size={13} />
                            {T.downloadLabel}
                          </a>
                        </div>
                        <img
                          src={`${packaging.cover_9x16_url}?v=${encodeURIComponent(draft.updated_at)}`}
                          alt={T.cover9x16Label}
                          loading="lazy"
                          decoding="async"
                          className="mx-auto aspect-[9/16] max-h-64 rounded-lg border border-line object-cover bg-card"
                        />
                      </div>
                    )}

                    {packaging.youtube_3x2_url && (
                      <div className="space-y-2 rounded-inner border border-line bg-soft p-3">
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-tiny font-bold text-text">{T.cover3x2Label}</span>
                          <a
                            href={packaging.youtube_3x2_url}
                            download={`${draft.slug}-youtube-3x2.jpg`}
                            className="inline-flex items-center gap-1 text-tiny font-bold text-brand hover:underline"
                          >
                            <DownloadIcon size={13} />
                            {T.downloadLabel}
                          </a>
                        </div>
                        <img
                          src={`${packaging.youtube_3x2_url}?v=${encodeURIComponent(draft.updated_at)}`}
                          alt={T.cover3x2Label}
                          loading="lazy"
                          decoding="async"
                          className="w-full aspect-[3/2] rounded-lg border border-line object-cover bg-card"
                        />
                      </div>
                    )}
                  </div>
                )}
              </Card>
            )}
          </div>

          {/* CỘT PHẢI CỐ ĐỊNH (380px): CHỈNH TÂM, STORYBOARD, VIDEO */}
          <aside className="xl:w-[380px] xl:sticky xl:top-6 self-start">
            <Card className="space-y-3.5 p-4">
              <div className="flex items-center justify-between gap-2">
                <h2 className="text-tiny font-extrabold uppercase tracking-wider text-muted">
                  {T.stageTitle}
                </h2>
                {selectedBeat && <Badge tone="viralls">{selectedBeat.id}</Badge>}
              </div>

              <SegmentedControl
                aria-label={T.stageTitle}
                roleMode="tab"
                fullWidth
                value={rightTab}
                onChange={setRightTab}
                options={[
                  { value: 'focus', label: T.stageTabFocus },
                  { value: 'storyboard', label: T.stageTabStoryboard },
                  { value: 'video', label: T.stageTabVideo },
                ]}
              />

              <SafeZoneToolbar platform={safeZone} onChange={setSafeZone} />

              {rightTab === 'focus' && (
                <FocusPickerPreview
                  beat={selectedBeat}
                  frameUrl={activeFrameUrl}
                  safeZone={safeZone}
                  onChangeFocus={handleFocusChange}
                />
              )}

              {rightTab === 'storyboard' && (
                <div className="space-y-3">
                  {storyboardUrl ? (
                    <div
                      className="relative overflow-hidden rounded-[18px] p-2"
                      style={{
                        background:
                          'linear-gradient(160deg, #1E1B4B 0%, #312E81 55%, #1E293B 100%)',
                        border: '2px solid rgba(129, 140, 248, 0.35)',
                      }}
                    >
                      <img
                        src={`${storyboardUrl}?v=${encodeURIComponent(draft?.updated_at ?? '')}`}
                        alt={T.stageTabStoryboard}
                        loading="lazy"
                        decoding="async"
                        className="w-full rounded-lg object-contain"
                      />
                    </div>
                  ) : (
                    <p className="rounded-inner border border-line bg-soft px-3 py-6 text-center text-small text-muted">
                      {T.storyboardEmpty}
                    </p>
                  )}

                  {preflightReport && (
                    <div className="space-y-2">
                      <div className="flex items-center justify-between text-tiny">
                        <Badge tone={preflightReport.ok ? 'ok' : 'danger'}>
                          {preflightReport.ok ? T.preflightOk : T.preflightHasErrors}
                        </Badge>
                        <span className="num text-muted">
                          {preflightReport.beat_count} beat · {preflightReport.elapsed_ms} ms
                        </span>
                      </div>
                      {preflightReport.issues.length > 0 && (
                        <ul
                          data-testid="viralls-preflight-issues"
                          className="max-h-48 space-y-1.5 overflow-y-auto pr-1"
                        >
                          {preflightReport.issues.map((iss, idx) => (
                            <li
                              key={`${iss.code}-${idx}`}
                              className={cx(
                                'rounded-inner border px-2.5 py-2 text-tiny',
                                iss.level === 'error'
                                  ? 'border-danger/30 bg-danger-soft text-danger'
                                  : 'border-amber-500/30 bg-soft text-text',
                              )}
                            >
                              <strong>
                                {iss.beat_id ? `[${iss.beat_id}] ` : ''}
                                {iss.code}:
                              </strong>{' '}
                              {iss.message}
                            </li>
                          ))}
                        </ul>
                      )}
                    </div>
                  )}
                </div>
              )}

              {rightTab === 'video' && (
                <div className="space-y-3">
                  {urls?.final && urls?.preview && (
                    <SegmentedControl
                      aria-label="Chọn bản video xem trước"
                      fullWidth
                      value={videoMode}
                      onChange={setVideoMode}
                      options={[
                        { value: 'final', label: 'Bản đẹp 60fps' },
                        { value: 'preview', label: 'Xem nhanh 10s' },
                      ]}
                    />
                  )}

                  {activeVideoUrl ? (
                    <VirallsVideoStage
                      src={`${activeVideoUrl}?v=${encodeURIComponent(draft?.updated_at ?? '')}`}
                      safeZone={safeZone}
                    />
                  ) : (
                    <p className="rounded-inner border border-line bg-soft px-3 py-8 text-center text-small text-muted">
                      {T.videoEmpty}
                    </p>
                  )}
                </div>
              )}
            </Card>
          </aside>
        </div>
      </main>

      {confirmDeleteOpen && draft && (
        <ConfirmDialog
          title={T.deleteConfirmTitle}
          message={T.deleteConfirmMsg(draft.slug)}
          confirmLabel={vi.studioShell.deleteProject}
          danger
          busy={deleteMut.isPending}
          onConfirm={() => deleteMut.mutate(draft.slug)}
          onCancel={() => setConfirmDeleteOpen(false)}
        />
      )}
    </div>
  );
}
