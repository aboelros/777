import React from 'react';
import logoSrc from '@/assets/brand/automio-symbol.png';

/**
 * Automio Brand Mark Symbol
 * Renders the new ribbon brand mark symbol with responsive scaling.
 */
export default function LogoSymbol({ size = 36, className = '', animated = true }) {
  const numericSize =
    typeof size === 'number'
      ? size
      : { sm: 28, md: 36, lg: 44, xl: 56 }[size] || 36;

  return (
    <div
      className={`logo-symbol-wrapper ${className}`}
      style={{
        position: 'relative',
        display: 'inline-flex',
        alignItems: 'center',
        justifyContent: 'center',
        flexShrink: 0,
        width: numericSize,
        height: numericSize,
      }}
    >
      <img
        src={logoSrc}
        alt="Automio Logo"
        width={numericSize}
        height={numericSize}
        style={{
          width: '100%',
          height: '100%',
          objectFit: 'contain',
          position: 'relative',
          zIndex: 1,
          transition: 'transform 0.3s ease-out',
          filter: animated ? 'drop-shadow(0 0 10px rgba(56, 189, 248, 0.35))' : 'none',
        }}
        draggable={false}
      />
    </div>
  );
}

export { LogoSymbol };
