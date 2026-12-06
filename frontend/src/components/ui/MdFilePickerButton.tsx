import { Paperclip } from "lucide-react";
import { useRef, type ReactNode } from "react";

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
  ariaLabel = "添加附件",
  title = "添加附件",
  className = "",
  children,
}: MdFilePickerButtonProps) {
  const inputRef = useRef<HTMLInputElement>(null);

  return (
    <>
      <input
        ref={inputRef}
        type="file"
        accept={accept}
        multiple={multiple}
        disabled={disabled}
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
        aria-label={ariaLabel}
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
