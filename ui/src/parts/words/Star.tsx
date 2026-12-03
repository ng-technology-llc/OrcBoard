import React, { useId } from 'react';
import './words.css';

export interface StarProps {
  spin?: boolean;
  className?: string;
}

export function Star({
  spin = true,
  className = '',
}: StarProps): React.JSX.Element {
  const id = useId();
  const fullClass = `star-ast ${spin ? 'star-spin' : ''} ${className}`.trim();

  return (
    <span
      id={id}
      className={fullClass}
      data-testid="star"
      aria-hidden="true"
    >
      ✻
    </span>
  );
}
