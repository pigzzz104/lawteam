import { Paperclip } from "lucide-react";
import { isValidElement, useRef, type ReactNode } from "react";

function hasTextContent(node: ReactNode): boolean {
  if (typeof node === "string" || typeof node === "number") {
    return String(node).trim().length > 0;
  }
  if (Array.isArray(node)) {
    return node.some(hasTextContent);
  }
  if (isValidElement<{ children?: ReactNode }>(node)) {
    return hasTextContent(node.props.children);
  }
  return false;
}

interface MdFilePickerButtonProps {
  onSelect: (files: File[]) => void;
  accept?: string;
  multiple?: boolean;
  disabled?: boolean;
  ariaLabel?: string;
  title?: string;
  className?: string;
  children?: ReactNode;
}

export function MdFilePickerButton({
  onSelect,
  accept,
  multiple = true,
  disabled = false,
  ariaLabel,
  title = "添加附件",
  className = "",
  children,
}: MdFilePickerButtonProps) {
  const inputRef = useRef<HTMLInputElement>(null);
  const resolvedAriaLabel =
    ariaLabel ?? (children === undefined || hasTextContent(children) ? undefined : title);

  return (
    <>
      <input
        ref={inputRef}
        type="file"
        accept={accept}
        multiple={multiple}
        disabled={disabled}
        tabIndex={-1}
        aria-hidden="true"
        className="sr-only"
        onChange={(e) => {
          const picked = e.target.files ? Array.from(e.target.files) : [];
          if (picked.length > 0) {
            onSelect(picked);
          }
          e.currentTarget.value = "";
        }}
      />
      <button
        type="button"
        disabled={disabled}
        aria-label={resolvedAriaLabel}
        title={title}
        onClick={() => {
          if (!disabled) inputRef.current?.click();
        }}
        className={
          className ||
          "lt-chip cursor-pointer disabled:cursor-not-allowed disabled:opacity-50"
        }
      >
        {children ?? (
          <>
            <Paperclip className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <span>附件</span>
          </>
        )}
      </button>
    </>
  );
}
