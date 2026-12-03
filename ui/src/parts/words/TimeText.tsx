import React, { useEffect, useState } from 'react';
import { clock, ago, type TimeInput } from '../../model/time';
import './words.css';

export interface TimeTextProps {
  at?: TimeInput;
  since?: TimeInput;
  mode?: 'clock' | 'ago';
  prefix?: string;
  suffix?: string;
  now?: TimeInput;
  className?: string;
}

export function TimeText({
  at,
  since,
  mode,
  prefix = '',
  suffix = '',
  now,
  className = '',
}: TimeTextProps): React.JSX.Element {
  const isRelative = mode === 'ago' || (since !== undefined && at === undefined);
  const targetTime = since !== undefined ? since : at;

  const [formatted, setFormatted] = useState<string>(() => {
    if (targetTime === undefined || targetTime === null) return '';
    return isRelative ? ago(targetTime, now) : clock(targetTime, now);
  });

  useEffect(() => {
    if (!isRelative || targetTime === undefined || targetTime === null) {
      if (targetTime !== undefined && targetTime !== null) {
        setFormatted(clock(targetTime, now));
      }
      return;
    }

    const update = (): void => {
      setFormatted(ago(targetTime, now));
    };

    update();
    const interval = setInterval(update, 1000);
    return () => clearInterval(interval);
  }, [isRelative, targetTime, now]);

  if (!formatted) return <span className={`timetext ${className}`.trim()} />;

  const display = `${prefix}${formatted}${suffix}`;
  return (
    <span className={`timetext ${className}`.trim()} data-testid="time-text">
      {display}
    </span>
  );
}
