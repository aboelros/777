import React from 'react';
import PropTypes from 'prop-types';
import { cn } from '@/lib/utils';

/**
 * Master Automio Brand Symbol
 * Renders the new ribbon brand mark with luminous core glow and responsive sizing.
 */
export default function LogoSymbol({ size = 36, className = '', animated = true }) {
  const numericSize =
    typeof size === 'number'
      ? size
      : { sm: 28, md: 36, lg: 44, xl: 56 }[size] || 36;

  return (
    <div
      className={cn(
        'relative inline-flex items-center justify-center flex-shrink-0 group cursor-pointer select-none',
        className
      )}
      style={{ width: numericSize, height: numericSize }}
    >
      <div className="absolute inset-0 rounded-xl bg-sky-500/0 group-hover:bg-sky-500/25 blur-md transition-all duration-300 pointer-events-none" />

      <img
        src="/automio-symbol.svg"
        alt="Automio"
        width={numericSize}
        height={numericSize}
        decoding="async"
        className={cn(
          'w-full h-full object-contain relative z-10 transition-transform duration-300 ease-out group-hover:scale-105',
          animated ? 'drop-shadow-[0_0_10px_rgba(56,189,248,0.35)]' : ''
        )}
        draggable={false}
      />
    </div>
  );
}

LogoSymbol.propTypes = {
  size: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  className: PropTypes.string,
  animated: PropTypes.bool
};

export { LogoSymbol };
