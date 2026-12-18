import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { api } from '../api/endpoints';
import type { AppSettings, WatermarkSettings } from '../api/types';

export const DEFAULT_WM: WatermarkSettings = {
  enabled: true,
  mode: 'logo',
  text: '@HayBietTuot',
  logo_path: 'brand/hbt-logo-mark.png',
  position: 'bottom-right',
  opacity: 0.4,
};

export function useWatermarkSettings() {
  const queryClient = useQueryClient();
  const { data: settings } = useQuery({
    queryKey: ['settings'],
    queryFn: () => api.getAppSettings(),
  });

  const wm: WatermarkSettings = { ...DEFAULT_WM, ...(settings?.watermark ?? {}) };

  const save = useMutation({
    mutationFn: (nextWm: WatermarkSettings) => {
      const base: AppSettings = settings ?? {
        default_fps: 60,
        theme: { primary: '#146268', accent: '#DE5C48' },
        whisper_model: 'auto',
        whisper_timeout_seconds: 900,
      };
      return api.saveAppSettings({ ...base, watermark: nextWm });
    },
    onSuccess: (saved) => {
      queryClient.setQueryData(['settings'], saved);
    },
  });

  const updateWm = (patch: Partial<WatermarkSettings>) => {
    save.mutate({ ...wm, ...patch });
  };

  return { wm, updateWm, isSaving: save.isPending };
}
