import { useState } from 'react';
import type { SafeZonePlatform } from '../components/SafeZoneOverlay';

export function useSafeZone(initial: SafeZonePlatform = 'none') {
  const [platform, setPlatform] = useState<SafeZonePlatform>(initial);
  return { platform, setPlatform };
}
