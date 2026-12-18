import { fireEvent, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { Route, Routes } from 'react-router-dom';
import { renderWithProviders } from '../../test/render';
import { json, stubFetch } from '../../test/fakes';
import { ChattingHome } from './ChattingHome';
import { ChattingEditor } from './ChattingEditor';

afterEach(() => vi.unstubAllGlobals());

describe('Chatting Pages (Vitest)', () => {
  it('ChattingHome: hiển thị tiêu đề, ô nhập và các nút chọn', async () => {
    stubFetch({
      'GET /api/chatting/status': {
        gemini_configured: true,
        model_available: true,
        model_name: 'gemini-3.8-flash',
        stickers: { soc: 2, cuoi: 1 },
        total_stickers: 3,
      },
      'GET /api/chatting/projects': [
        {
          slug: 'du-an-mau',
          title: 'Dự án chat mẫu',
          platform: 'messenger',
          updated_at: '2026-11-09T09:00:00Z',
          characters_count: 2,
          messages_count: 8,
          has_render: true,
          timings: { llm_s: 1.2 },
        },
      ],
    });

    renderWithProviders(<ChattingHome />, '/chatting');

    expect(await screen.findByRole('heading', { name: 'Chatting' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Từ bài viết' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Dán kịch bản' })).toBeInTheDocument();
    expect(screen.queryByText(/Zalo/i)).toBeNull();
    expect(screen.getByPlaceholderText('Dán link Reddit hoặc dán câu chuyện…')).toBeInTheDocument();
    expect(screen.getByText('Messenger')).toBeInTheDocument();
    expect(screen.getByText('Instagram')).toBeInTheDocument();
    expect(screen.getByRole('switch', { name: 'Tự tải tài nguyên online' })).toHaveAttribute(
      'aria-checked',
      'true',
    );
    expect(screen.getByText('Tạo video')).toBeInTheDocument();
    expect(await screen.findByText('Dự án chat mẫu')).toBeInTheDocument();
  });

  it('ChattingEditor: hiển thị đủ 3 cột biên tập và xem trước', async () => {
    const mockDoc = {
      hbt_chat: 1,
      title: 'Đoạn chat vui',
      platform: 'messenger',
      source: { kind: 'pasted' },
      background: { name: 'minecraft4-1080p60', seed: 7 },
      characters: [
        { id: 'me', name: 'Tôi', side: 'right', voice: 'Adam bựa' },
        { id: 'a', name: 'Linh', side: 'left', voice: 'Trúc Ly' },
      ],
      messages: [
        { from: 'a', text: 'Ngủ chưa bạn?', sticker: null },
        { from: 'me', text: 'Chưa, đang thức nè', sticker: 'cuoi' },
      ],
    };

    stubFetch({
      'GET /api/chatting/test-slug': {
        slug: 'test-slug',
        doc: mockDoc,
        source: { title: 'Đoạn chat vui', body: '...' },
        renders: [],
        preview_url: null,
      },
    });

    renderWithProviders(
      <Routes>
        <Route path="/chatting/:slug" element={<ChattingEditor />} />
      </Routes>,
      '/chatting/test-slug',
    );

    expect(await screen.findByText('Đoạn chat vui')).toBeInTheDocument();
    expect(screen.getByText('Nhân vật')).toBeInTheDocument();
    expect(screen.getByText('Danh sách tin nhắn (2)')).toBeInTheDocument();
    expect(screen.getByText('Xem trước')).toBeInTheDocument();
    expect(screen.getByText('Xem nhanh')).toBeInTheDocument();
    expect(screen.getByText('Xuất bản đẹp')).toBeInTheDocument();
  });

  it('ChattingEditor: hiển thị thông báo cảnh báo cắt tin và bỏ sticker nếu có', async () => {
    const mockDocWithWarnings = {
      hbt_chat: 1,
      title: 'Đoạn chat có cảnh báo',
      platform: 'messenger',
      source: { kind: 'pasted' },
      background: { name: 'minecraft4-1080p60', seed: 7 },
      characters: [
        { id: 'me', name: 'Tôi', side: 'right', voice: 'Adam bựa' },
        { id: 'a', name: 'Linh', side: 'left', voice: 'Trúc Ly' },
      ],
      messages: [
        { from: 'a', text: 'Ngủ chưa bạn?', sticker: null },
        { from: 'me', text: 'Chưa, đang thức nè', sticker: 'cuoi' },
      ],
      warnings: [
        'Đã cắt bớt 2 tin nhắn ở giữa (giữ tin đầu và 2 tin cuối) để kịch bản không vượt quá 900 ký tự.',
        'Đã bỏ 3 sticker dư thừa để đảm bảo tối đa 1 sticker mỗi 3 tin nhắn.',
      ],
    };

    stubFetch({
      'GET /api/chatting/warn-slug': {
        slug: 'warn-slug',
        doc: mockDocWithWarnings,
        source: { title: 'Đoạn chat có cảnh báo', body: '...' },
        renders: [],
        preview_url: null,
      },
    });

    renderWithProviders(
      <Routes>
        <Route path="/chatting/:slug" element={<ChattingEditor />} />
      </Routes>,
      '/chatting/warn-slug',
    );

    expect(await screen.findByText(/Lưu ý kịch bản/)).toBeInTheDocument();
    expect(screen.getByText(/Đã cắt bớt 2 tin nhắn/)).toBeInTheDocument();
    expect(screen.getByText(/Đã bỏ 3 sticker dư thừa/)).toBeInTheDocument();
  });

  it('ChattingEditor: hiển thị màn hình tiến trình khi job đang running', async () => {
    stubFetch({
      'GET /api/chatting/running-slug': {
        slug: 'running-slug',
        doc: null,
        source: null,
        renders: [],
        preview_url: null,
        job: {
          job_id: 'job-123',
          slug: 'running-slug',
          status: 'running',
          phase: 'llm',
          percent: 45,
          text: 'Gemini đang viết kịch bản chat...',
        },
      },
      'GET /api/chatting/running-slug/job': {
        job_id: 'job-123',
        slug: 'running-slug',
        status: 'running',
        phase: 'llm',
        percent: 45,
        text: 'Gemini đang viết kịch bản chat...',
      },
    });

    renderWithProviders(
      <Routes>
        <Route path="/chatting/:slug" element={<ChattingEditor />} />
      </Routes>,
      '/chatting/running-slug',
    );

    expect(await screen.findByText('Đang tạo video Chatting...')).toBeInTheDocument();
    expect(screen.getAllByText('Gemini đang viết kịch bản chat...').length).toBeGreaterThan(0);
    expect(screen.getByText('45%')).toBeInTheDocument();
  });

  it('ChattingEditor: hiện badge Mới tải và bấm Đổi cái khác gọi reroll-asset', async () => {
    const initialDoc = {
      hbt_chat: 1,
      title: 'Đoạn chat có meme',
      platform: 'messenger',
      auto_fetch_online: true,
      source: { kind: 'pasted' },
      background: { name: 'minecraft4-1080p60', seed: 7 },
      characters: [
        { id: 'me', name: 'Tôi', side: 'right', voice: 'Adam bựa' },
        { id: 'a', name: 'Linh', side: 'left', voice: 'Trúc Ly' },
      ],
      messages: [
        {
          from: 'a',
          text: 'Sốc thật sự!',
          sticker: 'soc',
          meme_id: 'giphy-cat1',
          asset_origin: 'online_fetched',
        },
        { from: 'me', text: 'Tin 2', sticker: null },
      ],
    };

    const updatedDoc = {
      ...initialDoc,
      messages: [{ ...initialDoc.messages[0], meme_id: 'giphy-cat2' }, initialDoc.messages[1]],
    };

    let rerolled = false;
    stubFetch({
      'GET /api/chatting/asset-slug': () =>
        json({
          slug: 'asset-slug',
          doc: rerolled ? updatedDoc : initialDoc,
          source: { title: 'Đoạn chat có meme', body: '...' },
          renders: [],
          preview_url: null,
        }),
      'POST /api/chatting/asset-slug/messages/0/reroll-asset': () => {
        rerolled = true;
        return json({
          ok: true,
          msg_id: 0,
          message: updatedDoc.messages[0],
          doc: updatedDoc,
        });
      },
    });

    renderWithProviders(
      <Routes>
        <Route path="/chatting/:slug" element={<ChattingEditor />} />
      </Routes>,
      '/chatting/asset-slug',
    );

    expect(await screen.findByText('giphy-cat1')).toBeInTheDocument();
    expect(screen.getByText('Mới tải')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Đổi cái khác' }));
    expect(await screen.findByText('giphy-cat2')).toBeInTheDocument();
  });

  it('ChattingEditor: tìm ảnh/GIF online, gắn 1 click vào tin nhắn và hiện thumbnail + nút gỡ', async () => {
    const initialDoc = {
      hbt_chat: 1,
      title: 'Đoạn chat media online',
      platform: 'messenger',
      auto_fetch_online: true,
      source: { kind: 'pasted' },
      background: { name: 'minecraft4-1080p60', seed: 7 },
      characters: [
        { id: 'me', name: 'Tôi', side: 'right', voice: 'Adam bựa' },
        { id: 'a', name: 'Linh', side: 'left', voice: 'Trúc Ly' },
      ],
      messages: [
        {
          from: 'a',
          text: 'Nhìn ảnh này xem',
          media_hint: 'funny cat',
          media_type: 'none',
          media_path: null,
        },
        { from: 'me', text: 'Đâu đâu', sticker: null },
      ],
    };

    const attachedDoc = {
      ...initialDoc,
      messages: [
        { ...initialDoc.messages[0], media_type: 'image', media_path: 'media/cat123.png' },
        initialDoc.messages[1],
      ],
    };

    let attached = false;
    let cleared = false;
    stubFetch({
      'GET /api/chatting/media-slug': () =>
        json({
          slug: 'media-slug',
          doc: cleared ? initialDoc : attached ? attachedDoc : initialDoc,
          source: { title: 'Đoạn chat media online', body: '...' },
          renders: [],
          preview_url: null,
        }),
      'GET /api/chatting/media-slug/media-search': () =>
        json({
          query: 'funny cat',
          kind: 'all',
          items: [
            {
              id: 'px-1',
              title: 'Funny Cat Photo',
              thumb_url: 'https://example.com/cat_thumb.jpg',
              download_url: 'https://example.com/cat_full.jpg',
              media_type: 'image',
              ext: '.jpg',
              source: 'pixabay',
            },
          ],
        }),
      'POST /api/chatting/media-slug/messages/0/media-attach': () => {
        attached = true;
        return json({
          ok: true,
          msg_id: 0,
          media_type: 'image',
          media_path: 'media/cat123.png',
          message: attachedDoc.messages[0],
          doc: attachedDoc,
        });
      },
      'PUT /api/chatting/media-slug': () => {
        cleared = true;
        return json({ ok: true, doc: initialDoc });
      },
    });

    renderWithProviders(
      <Routes>
        <Route path="/chatting/:slug" element={<ChattingEditor />} />
      </Routes>,
      '/chatting/media-slug',
    );

    const openPickerBtn = await screen.findByRole('button', { name: 'Tìm ảnh / GIF' });
    fireEvent.click(openPickerBtn);

    const searchInput = await screen.findByPlaceholderText('Nhập từ khóa ảnh, GIF hoặc clip ngắn…');
    expect(searchInput).toHaveValue('funny cat');

    fireEvent.click(screen.getByRole('button', { name: 'Tìm' }));
    const resultBtn = await screen.findByText('Funny Cat Photo');
    fireEvent.click(resultBtn.closest('button')!);

    const thumb = await screen.findByAltText('media/cat123.png');
    expect(thumb).toHaveAttribute('src', '/api/chatting/media-slug/media/cat123.png');

    const removeBtn = screen.getByRole('button', { name: 'Gỡ media' });
    fireEvent.click(removeBtn);
    expect(await screen.findByText('Tải từ máy')).toBeInTheDocument();
  });

  it('ChattingHome: Story Radar gợi ý 1 chạm điền sẵn nội dung và nền tảng', async () => {
    stubFetch({
      'GET /api/chatting/status': {
        gemini_configured: true,
        model_available: true,
        model_name: 'gemini-3.1-flash-lite',
        stickers: { soc: 1 },
        total_stickers: 1,
      },
      'GET /api/chatting/projects': [],
      'POST /api/chatting/discover': () =>
        json({
          ok: true,
          source: 'topic',
          topic_hint: 'cong_so',
          fallback: false,
          ideas: [
            {
              title: 'Sếp nhắn giao việc lúc 11h đêm',
              hook: 'Nhắn hỏi thăm cực ngọt rồi bẻ lái chốt slide 8h sáng',
              premise: 'Quản lý nhắn riêng tối muộn làm nhân viên trở tay không kịp.',
              suggested_characters: ['Linh', 'Sếp Hoàng'],
              platform_hint: 'instagram',
              source_url: '',
              source_credit: '',
            },
          ],
        }),
    });

    renderWithProviders(<ChattingHome />, '/chatting');

    expect(await screen.findByText('Gợi ý truyện chat hôm nay')).toBeInTheDocument();
    const chipBtn = screen.getByRole('button', { name: 'Công sở' });
    fireEvent.click(chipBtn);

    const ideaCard = await screen.findByText('Sếp nhắn giao việc lúc 11h đêm');
    fireEvent.click(ideaCard.closest('button')!);

    const textarea = screen.getByPlaceholderText('Dán link Reddit hoặc dán câu chuyện…');
    expect((textarea as HTMLTextAreaElement).value).toContain('Sếp nhắn giao việc lúc 11h đêm');
    expect((textarea as HTMLTextAreaElement).value).toContain('Linh, Sếp Hoàng');
  });
});
