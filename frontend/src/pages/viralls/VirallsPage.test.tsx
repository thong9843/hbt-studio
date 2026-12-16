import { act, fireEvent, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Route, Routes } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { AppLayout } from '../../components/layout/AppLayout';
import { NewProjectProvider } from '../../components/NewProjectDialog';
import { resetActiveStreams } from '../../hooks/useJob';
import { FakeEventSource, json as jsonResp, stubFetch } from '../../test/fakes';
import { renderWithProviders } from '../../test/render';
import { AssetHubPage } from '../AssetHubPage';
import { HomePage } from '../HomePage';
import { VirallsPage } from './VirallsPage';

afterEach(() => {
  resetActiveStreams();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const health = {
  ok: true,
  ffmpeg: true,
  whisper: true,
  gpu: false,
  vieneu: true,
  vieneu_note: null,
  missing: [],
};

const demoDetail = {
  project: {
    slug: 'demo-viralls',
    source: {
      url: 'https://youtube.com/shorts/abc',
      platform: 'youtube',
      video_id: 'abc',
      channel_name: 'Kênh Gốc',
      channel_handle: '@kenh_goc',
      original_title: 'Video Gốc Demo',
      duration_sec: 12.0,
      auto_cleanup_source: true,
    },
    style: {
      narrative_tone: 'shock_twist',
      frame_layout: 'smart_blur',
      headline_text: 'SỰ THẬT BẤT NGỜ',
      credit_label: 'Credit: @kenh_goc',
      voice_id: 'adam_bua',
      voice_speed: 1.08,
      music_mood: 'kich_tinh',
      include_outro: true,
    },
    beats: [
      {
        id: 'b01',
        beat_role: 'hook',
        intensity: 5,
        src_start: 0.0,
        src_end: 2.5,
        voice: 'Mở đầu cực cuốn hút.',
        orig_audio_mode: 'mute',
        impact_fx: 'slow_push_in',
        impact_offset_ratio: 0.65,
        focus_xy: [0.5, 0.5],
        callout_text: null,
        sfx_query: null,
      },
      {
        id: 'b02',
        beat_role: 'twist',
        intensity: 4,
        src_start: 2.5,
        src_end: 6.0,
        voice: 'Cú bẻ lái ngay tại đây.',
        orig_audio_mode: 'low',
        impact_fx: 'freeze_red_callout',
        impact_offset_ratio: 0.65,
        focus_xy: [0.6, 0.4],
        callout_text: 'CHẤN ĐỘNG',
        sfx_query: 'boom',
      },
    ],
    thumbnail: {
      preset: 'red_spotlight',
      hook_text: 'SỰ THẬT BẤT NGỜ',
      hero_beat_id: 'b02',
      focus_xy: [0.6, 0.4],
    },
    publish_draft: {},
    created_at: '2026-12-02T00:00:00Z',
    updated_at: '2026-12-02T00:00:00Z',
  },
  files: {
    has_source: true,
    has_contact_sheet: true,
    has_preflight: true,
    has_preview: true,
    has_final: true,
    has_publish_kit: true,
    has_thumbnails: true,
  },
  packaging: {
    publish_kit: {
      titles: ['Tiêu đề A', 'Tiêu đề B', 'Tiêu đề C'],
      source_credit: 'Credit: @kenh_goc',
      source_url: 'https://youtube.com/shorts/abc',
    },
    publish_txt: 'Tiêu đề A\nCredit: @kenh_goc\nSource: https://youtube.com/shorts/abc',
    cover_9x16_url: '/api/viralls/projects/demo-viralls/file/renders/cover_9x16.jpg',
    youtube_3x2_url: '/api/viralls/projects/demo-viralls/file/renders/youtube_3x2.jpg',
  },
  urls: {
    contact_sheet: '/api/viralls/projects/demo-viralls/file/contact_sheet.jpg',
    preflight: '/api/viralls/projects/demo-viralls/file/preflight_contact_sheet.jpg',
    preview: '/api/viralls/projects/demo-viralls/file/renders/preview_10s.mp4',
    final: '/api/viralls/projects/demo-viralls/file/renders/final.mp4',
  },
};

function baseRoutes(extra: Record<string, unknown> = {}) {
  return {
    'GET /api/health': health,
    'GET /api/projects': [],
    'GET /api/jobs': [],
    'GET /api/voices': {
      ok: true,
      provider: 'vieneu',
      voices: [{ id: 'adam_bua', label: 'Adam Bua' }],
    },
    'GET /api/music': [
      {
        id: 'drama-slow-burn-confession',
        file: 'alex-morgan-drama-slow-burn-confession-578478.mp3',
        title: 'Drama Slow Burn Confession',
        artist: 'Alex Morgan',
        source: 'Pixabay',
        url: '',
        license: 'Pixabay',
        moods: ['drama', 'kịch tính'],
        bpm: null,
      },
    ],
    'GET /api/viralls/projects': {
      items: [
        {
          slug: 'demo-viralls',
          title: 'SỰ THẬT BẤT NGỜ',
          credit_label: 'Credit: @kenh_goc',
          beat_count: 2,
          duration_sec: 12.0,
          updated_at: '2026-12-02T00:00:00Z',
          files: demoDetail.files,
        },
      ],
    },
    'GET /api/viralls/projects/demo-viralls': demoDetail,
    ...extra,
  };
}

describe('VirallsPage & Navigation Integration (Packet V4)', () => {
  it('switches Link / Radar tabs, scans channel Radar, and picks a candidate', async () => {
    const user = userEvent.setup();
    stubFetch(
      baseRoutes({
        'POST /api/viralls/radar': {
          items: [
            {
              video_id: 'clip99',
              url: 'https://youtube.com/shorts/clip99',
              title: 'Khoảnh khắc triệu view',
              channel: '@science_daily',
              duration: 32,
              duration_sec: 32,
              view_count: 420000,
              thumbnail: '',
              viral_score: 94,
              curiosity_hook: 'Tại sao nước lại đóng băng ngược?',
              reason: 'Nhịp dồn dập',
            },
          ],
        },
      }),
    );

    renderWithProviders(
      <Routes>
        <Route path="/viralls" element={<VirallsPage />} />
      </Routes>,
      '/viralls?slug=demo-viralls',
    );

    await user.click(await screen.findByRole('tab', { name: 'Radar kênh' }));
    const radarInput = screen.getByLabelText('Kênh @handle hoặc từ khóa xu hướng');
    await user.type(radarInput, '@science_daily');
    await user.click(screen.getByRole('button', { name: 'Quét Radar' }));

    expect(await screen.findByText('Khoảnh khắc triệu view')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Chọn clip này' }));

    const urlField = await screen.findByLabelText(
      'Link video nguồn (YouTube, Shorts, TikTok, Reels)',
    );
    expect(urlField).toHaveValue('https://youtube.com/shorts/clip99');
  });

  it('updates and clamps focus_xy when clicking FocusPickerPreview canvas', async () => {
    stubFetch(baseRoutes());

    renderWithProviders(
      <Routes>
        <Route path="/viralls" element={<VirallsPage />} />
      </Routes>,
      '/viralls?slug=demo-viralls',
    );

    await screen.findByTestId('viralls-beat-b01');
    const canvas = await screen.findByTestId('focus-picker-canvas');
    vi.spyOn(canvas, 'getBoundingClientRect').mockReturnValue({
      left: 0,
      top: 0,
      width: 200,
      height: 400,
      right: 200,
      bottom: 400,
      x: 0,
      y: 0,
      toJSON: () => ({}),
    });

    // Click giữa lệch (50, 120) -> (0.25, 0.30) = (25%, 30%)
    fireEvent.click(canvas, { clientX: 50, clientY: 120 });
    expect(screen.getByTestId('focus-coords')).toHaveTextContent('Tâm: 25% · 30%');
    expect(screen.getByTestId('viralls-beat-b01')).toHaveTextContent('Tâm 25% · 30%');

    // Click sát mép góc (0, 400) -> kẹp chặt về [0.05, 0.95] = (5%, 95%)
    fireEvent.click(canvas, { clientX: 0, clientY: 400 });
    expect(screen.getByTestId('focus-coords')).toHaveTextContent('Tâm: 5% · 95%');
  });

  it('pushes optimistic Viralls job to global SidebarRenderStatus with single EventSource (INV-10) and releases video on tab switch/unmount (INV-11)', async () => {
    const user = userEvent.setup();
    FakeEventSource.instances = [];
    vi.stubGlobal('EventSource', FakeEventSource);
    const pauseSpy = vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {});
    const loadSpy = vi.spyOn(HTMLMediaElement.prototype, 'load').mockImplementation(() => {});

    stubFetch(
      baseRoutes({
        'POST /api/viralls/projects/demo-viralls/render': {
          job_id: 'vir-job-1',
          slug: 'demo-viralls',
          mode: 'final',
        },
      }),
    );

    const { unmount } = renderWithProviders(
      <Routes>
        <Route element={<AppLayout />}>
          <Route path="/viralls" element={<VirallsPage />} />
        </Route>
      </Routes>,
      '/viralls?slug=demo-viralls',
    );

    // Mở Video tab -> kiểm tra preload="none", rồi chuyển lại Chỉnh tâm -> giải phóng src (INV-11)
    await user.click(await screen.findByRole('tab', { name: 'Video' }));
    const videoEl = document.querySelector('video') as HTMLVideoElement;
    expect(videoEl).not.toBeNull();
    expect(videoEl.getAttribute('preload')).toBe('none');

    await user.click(screen.getByRole('tab', { name: 'Chỉnh tâm' }));
    expect(pauseSpy).toHaveBeenCalled();
    expect(loadSpy).toHaveBeenCalled();

    // Bấm Xuất bản đẹp 60fps trong Popover Xuất video -> đẩy optimistic job lên SidebarRenderStatus
    await user.click(screen.getByRole('button', { name: /Xuất video/i }));
    await user.click(await screen.findByRole('button', { name: 'Xuất bản đẹp 60fps' }));

    const sidebarStatus = await screen.findByRole('status', { name: 'Đang dựng' });
    expect(sidebarStatus).toHaveTextContent('Viralls');
    expect(sidebarStatus).toHaveTextContent('SỰ THẬT BẤT NGỜ');
    expect(FakeEventSource.instances).toHaveLength(1);

    act(() => {
      FakeEventSource.instances[0].emit('progress', {
        progress: 40,
        step: 'Render',
        stage: 'Render',
        message: 'Đang dựng khung hình 60fps',
      });
    });
    expect(screen.getByRole('status', { name: 'Đang dựng' })).toHaveTextContent('40%');

    unmount();
  });

  it('shows Viralls in Sidebar, HomePage showcase & filter, and AssetHubPage filter', async () => {
    stubFetch({
      ...baseRoutes(),
      'GET /api/renders': {
        items: [
          {
            id: 'viralls:demo-viralls:renders:final.mp4',
            engine: 'viralls',
            slug: 'demo-viralls',
            title: 'Video Viralls Demo',
            video_url: '/api/renders/media/v1?kind=video',
            cover_url: null,
            publish_text: 'Credit: @kenh_goc',
            size_mb: 10.5,
            duration_sec: 15,
            created_at: '2026-12-02T00:00:00Z',
          },
        ],
      },
      'GET /api/asset-hub/music': { category: 'music', items: [] },
      'GET /api/asset-hub/backgrounds': { category: 'backgrounds', items: [] },
    });

    const first = renderWithProviders(
      <NewProjectProvider>
        <Routes>
          <Route element={<AppLayout />}>
            <Route path="/" element={<HomePage />} />
            <Route path="/viralls" element={<VirallsPage />} />
            <Route path="/library" element={<AssetHubPage />} />
          </Route>
        </Routes>
      </NewProjectProvider>,
      '/',
    );

    const nav = screen.getByRole('navigation', { name: 'Điều hướng chính' });
    expect(within(nav).getByRole('link', { name: 'Viralls' })).toHaveAttribute('href', '/viralls');
    expect(screen.getByRole('link', { name: 'Mở Viralls' })).toHaveAttribute('href', '/viralls');
    const rendersSection = await screen.findByRole('region', { name: 'Video đã xuất gần đây' });
    expect(within(rendersSection).getByRole('button', { name: 'Viralls' })).toBeInTheDocument();

    first.unmount();

    renderWithProviders(
      <Routes>
        <Route path="/library" element={<AssetHubPage />} />
      </Routes>,
      '/library',
    );
    const libSection = await screen.findByRole('region', { name: 'Video đã xuất trên hệ thống' });
    expect(within(libSection).getByRole('button', { name: 'Viralls' })).toBeInTheDocument();
  });

  it('shows red fallback warning banner, regenerates AI script, and renders V4.5 controls', async () => {
    const user = userEvent.setup();
    const fallbackDetail = structuredClone(demoDetail);
    (fallbackDetail.project as Record<string, unknown>).script_meta = {
      used_fallback: true,
      model_used: 'offline-fallback',
      fallback_reason: 'HTTP 503 Timeout',
    };
    const regeneratedDetail = structuredClone(demoDetail);
    (regeneratedDetail.project as Record<string, unknown>).script_meta = {
      used_fallback: false,
      model_used: 'gemini-3.1-flash-lite',
      fallback_reason: '',
    };
    regeneratedDetail.project.beats[0].voice = 'Kịch bản mới chuẩn xác từ Gemini Vision.';

    let regenCalls = 0;
    stubFetch(
      baseRoutes({
        'GET /api/viralls/projects/demo-viralls': fallbackDetail,
        'POST /api/viralls/projects/demo-viralls/regenerate-script': () => {
          regenCalls += 1;
          return jsonResp(regeneratedDetail);
        },
      }),
    );

    renderWithProviders(
      <Routes>
        <Route path="/viralls" element={<VirallsPage />} />
      </Routes>,
      '/viralls?slug=demo-viralls',
    );

    const banner = await screen.findByTestId('viralls-fallback-banner');
    expect(banner).toHaveTextContent('AI Vision chưa kết nối được');
    expect(banner).toHaveTextContent('HTTP 503 Timeout');

    // Switch tắt tiếng gốc + 3 nút chế độ vòng khoanh đỏ hiển thị đầy đủ
    expect(screen.getByRole('switch', { name: 'Tắt hẳn tiếng gốc khi đọc thoại' })).toBeChecked();
    await user.click(screen.getByRole('button', { name: 'Tắt vòng đỏ' }));
    expect(screen.getByRole('button', { name: 'Tắt vòng đỏ' })).toHaveAttribute(
      'aria-pressed',
      'true',
    );

    // Mở khung Ghi chú sự thật & Link tham khảo (tùy chọn) trên form Tạo dự án
    const toggles = screen.getAllByRole('button', {
      name: /Ghi chú sự thật & Link tham khảo/,
    });
    await user.click(toggles[0]);
    expect(screen.getAllByLabelText('Ghi chú sự thật / Bối cảnh nhân vật').length).toBeGreaterThan(
      0,
    );

    // Bấm nút Viết lại bằng AI (Gemini) trên banner đỏ
    await user.click(within(banner).getByRole('button', { name: 'Viết lại bằng AI (Gemini)' }));
    expect(regenCalls).toBe(1);
    expect(
      await screen.findByDisplayValue('Kịch bản mới chuẩn xác từ Gemini Vision.'),
    ).toBeInTheDocument();
    expect(screen.queryByTestId('viralls-fallback-banner')).not.toBeInTheDocument();
  });

  it('shows multi-segment badge and 3 duration preset chips (Ngắn ~45s / Chuẩn ~65s / Kể sâu ~100s)', async () => {
    const user = userEvent.setup();
    const longDetail = structuredClone(demoDetail);
    (longDetail.project.source as Record<string, unknown>).original_duration_sec = 1503.0;
    (longDetail.project.source as Record<string, unknown>).selected_story_chapter =
      'Bugatti tại Việt Nam';
    (longDetail.project.source as Record<string, unknown>).selected_segments = [
      {
        orig_start: 10,
        orig_end: 26,
        local_start: 0,
        local_end: 16,
        chapter_title: 'Intro',
        reason: '',
      },
      {
        orig_start: 760,
        orig_end: 780,
        local_start: 16,
        local_end: 36,
        chapter_title: 'Clash',
        reason: '',
      },
      {
        orig_start: 1240,
        orig_end: 1260,
        local_start: 36,
        local_end: 56,
        chapter_title: 'Fail',
        reason: '',
      },
    ];
    (longDetail.project.style as Record<string, unknown>).target_duration_preset = 'standard_65s';

    stubFetch(
      baseRoutes({
        'GET /api/viralls/projects/demo-viralls': longDetail,
      }),
    );

    renderWithProviders(
      <Routes>
        <Route path="/viralls" element={<VirallsPage />} />
      </Routes>,
      '/viralls?slug=demo-viralls',
    );

    expect(await screen.findByTestId('viralls-segments-badge')).toHaveTextContent(
      'Đã trích 3 khúc từ video 25:03',
    );
    expect(screen.getByTestId('viralls-chapter-badge')).toHaveTextContent(
      '1 góc truyện: Bugatti tại Việt Nam',
    );
    expect(screen.getByRole('combobox', { name: 'Nhạc nền (BGM)' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Nghe thử' })).toBeDisabled();
    const storyBtns = screen.getAllByRole('button', { name: 'Kể sâu ~100s' });
    await user.click(storyBtns[storyBtns.length - 1]);
    expect(storyBtns[storyBtns.length - 1]).toHaveAttribute('aria-pressed', 'true');
  });

  it('shows banned shot badge + 1-click unblock button and scrollable preflight issues box (V5.2)', async () => {
    const user = userEvent.setup();
    const overBanned = structuredClone(demoDetail);
    const nineBanned = ['S05', 'S06', 'S07', 'S08', 'S09', 'S10', 'S11', 'S12', 'S13'];
    (overBanned.project.source as Record<string, unknown>).banned_shot_ids = nineBanned;

    const cleared = structuredClone(demoDetail);
    (cleared.project.source as Record<string, unknown>).banned_shot_ids = [];

    let capturedPutBody: Record<string, unknown> | null = null;
    stubFetch(
      baseRoutes({
        'GET /api/viralls/projects/demo-viralls': overBanned,
        'POST /api/viralls/projects/demo-viralls/preflight': {
          ok: true,
          issues: [
            {
              level: 'warn',
              code: 'BANNED_SHOT_OVERLAP',
              beat_id: 'b01',
              message: 'b01 chạm shot S05, S06',
            },
          ],
          storyboard_url: '/api/viralls/projects/demo-viralls/file/preflight_contact_sheet.jpg',
          elapsed_ms: 42,
          beat_count: 2,
          total_duration_sec: 12.0,
        },
        'PUT /api/viralls/projects/demo-viralls': (_url: string, init?: RequestInit) => {
          capturedPutBody = JSON.parse(String(init?.body ?? '{}'));
          return jsonResp(cleared);
        },
      }),
    );

    renderWithProviders(
      <Routes>
        <Route path="/viralls" element={<VirallsPage />} />
      </Routes>,
      '/viralls?slug=demo-viralls',
    );

    const bannedBar = await screen.findByTestId('viralls-banned-shots-bar');
    expect(bannedBar).toHaveTextContent('Đang ẩn 9 shot host');

    await user.click(screen.getByRole('button', { name: 'Kiểm tra Preflight' }));
    const issuesList = await screen.findByTestId('viralls-preflight-issues');
    expect(issuesList).toHaveClass('max-h-48', 'overflow-y-auto');
    expect(issuesList).toHaveTextContent('b01 chạm shot S05, S06');

    await user.click(within(bannedBar).getByRole('button', { name: 'Bỏ chặn shot' }));
    expect(capturedPutBody).not.toBeNull();
    expect(
      ((capturedPutBody as Record<string, unknown> | null)?.source as Record<string, unknown>)
        ?.banned_shot_ids,
    ).toEqual([]);
    expect(screen.queryByTestId('viralls-banned-shots-bar')).not.toBeInTheDocument();

    // Kiểm tra đủ 5 preset thời lượng V5.3 (bao gồm Short ~30s và Chuyên sâu ~3 phút)
    for (const label of [
      'Short ~30s',
      'Ngắn ~45s',
      'Chuẩn ~65s',
      'Kể sâu ~100s',
      'Chuyên sâu ~3 phút',
    ]) {
      expect(screen.getAllByRole('button', { name: label }).length).toBeGreaterThanOrEqual(2);
    }
    const shortBtns = screen.getAllByRole('button', { name: 'Short ~30s' });
    await user.click(shortBtns[0]);
    expect(shortBtns[0]).toHaveAttribute('aria-pressed', 'true');
  });

  it('renders director model selector and passes director_model on create and regenerate', async () => {
    const user = userEvent.setup();
    let createPayload: Record<string, unknown> | null = null;
    let regenPayload: Record<string, unknown> | null = null;

    stubFetch(
      baseRoutes({
        'POST /api/viralls/projects': (_url: string, init?: RequestInit) => {
          createPayload = JSON.parse(String(init?.body ?? '{}'));
          return jsonResp({ job_id: 'job-dir-1', slug: 'demo-viralls' }, 202);
        },
        'POST /api/viralls/projects/demo-viralls/regenerate-script': (
          _url: string,
          init?: RequestInit,
        ) => {
          regenPayload = JSON.parse(String(init?.body ?? '{}'));
          return jsonResp(demoDetail);
        },
      }),
    );

    renderWithProviders(
      <Routes>
        <Route path="/viralls" element={<VirallsPage />} />
      </Routes>,
      '/viralls?slug=demo-viralls',
    );

    const createModelSel = await screen.findByRole('combobox', { name: 'Mô hình AI đạo diễn' });
    expect(createModelSel).toHaveTextContent('Gemini 3.5 Flash Lite · 500 lượt/ngày');
    await user.click(createModelSel);
    expect(
      screen.getByRole('option', { name: 'Gemini 3.6 Flash · Kịch bản sâu' }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole('option', { name: 'Gemini 3.5 Flash Lite · 500 lượt/ngày' }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole('option', { name: 'Gemini 3.1 Flash Lite · Siêu nhẹ' }),
    ).toBeInTheDocument();

    await user.click(screen.getByRole('option', { name: 'Gemini 3.5 Flash Lite · 500 lượt/ngày' }));
    await user.click(screen.getByRole('tab', { name: 'Dán link YouTube' }));
    await user.type(
      screen.getByPlaceholderText('https://youtube.com/shorts/... hoặc link video dài < 90s/clip'),
      'https://youtube.com/watch?v=NBXXv3YL9Zk',
    );
    await user.type(
      screen.getByLabelText('Góc khai thác / Câu hỏi chính (tùy chọn)'),
      'So sánh mua Honda CR-V cũ tầm 400 triệu',
    );
    await user.click(screen.getByRole('button', { name: 'Phân tích & Tạo kịch bản' }));
    expect(createPayload).not.toBeNull();
    expect((createPayload as Record<string, unknown> | null)?.mode).toBe('guided_link');
    expect((createPayload as Record<string, unknown> | null)?.story_angle).toBe(
      'So sánh mua Honda CR-V cũ tầm 400 triệu',
    );
    expect((createPayload as Record<string, unknown> | null)?.director_model).toBe(
      'gemini-3.5-flash-lite',
    );

    const editModelSel = screen.getByRole('combobox', { name: 'Mô hình AI đạo diễn dự án' });
    await user.click(editModelSel);
    await user.click(screen.getByRole('option', { name: 'Gemini 3.5 Flash Lite · 500 lượt/ngày' }));
    const ctxToggles = screen.getAllByRole('button', {
      name: /Ghi chú sự thật & Link tham khảo/,
    });
    await user.click(ctxToggles[ctxToggles.length - 1]);
    await user.click(screen.getByRole('button', { name: 'Viết lại kịch bản AI' }));
    expect(regenPayload).not.toBeNull();
    expect((regenPayload as Record<string, unknown> | null)?.director_model).toBe(
      'gemini-3.5-flash-lite',
    );

    const createNarrativeSel = screen.getByRole('combobox', { name: 'Luồng kịch bản' });
    expect(createNarrativeSel).toHaveTextContent('Bẻ lái bật ngửa');
    await user.click(createNarrativeSel);
    await user.click(screen.getByRole('option', { name: 'Giải mã sự thật' }));
    await user.click(screen.getByRole('button', { name: 'Phân tích & Tạo kịch bản' }));
    expect((createPayload as Record<string, unknown> | null)?.narrative_mode).toBe('truth_decode');
  }, 15_000);

  it('submits Topic-First Chat-to-Video payload from default tab (V6.2)', async () => {
    const user = userEvent.setup();
    let topicPayload: Record<string, unknown> | null = null;
    stubFetch(
      baseRoutes({
        'POST /api/viralls/projects': (_url: string, init?: RequestInit) => {
          topicPayload = JSON.parse(String(init?.body ?? '{}'));
          return jsonResp({ job_id: 'job-topic-1', slug: 'camry-2022' }, 202);
        },
      }),
    );

    renderWithProviders(
      <Routes>
        <Route path="/viralls" element={<VirallsPage />} />
      </Routes>,
      '/viralls?slug=demo-viralls',
    );

    const topicBox = await screen.findByLabelText('Ý tưởng / Câu lệnh tạo video');
    await user.type(topicBox, 'Sự thật Toyota Camry 2022 vì sao trở nên hot');
    await user.click(screen.getByRole('button', { name: 'Tìm nguồn & Tạo kịch bản' }));

    expect(topicPayload).not.toBeNull();
    expect((topicPayload as Record<string, unknown> | null)?.mode).toBe('topic_chat');
    expect((topicPayload as Record<string, unknown> | null)?.topic_prompt).toBe(
      'Sự thật Toyota Camry 2022 vì sao trở nên hot',
    );
    expect((topicPayload as Record<string, unknown> | null)?.url).toBe('');
  });
});
