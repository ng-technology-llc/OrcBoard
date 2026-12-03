export interface DialogOption {
  label: string;
  description: string;
}

export interface DialogData {
  tool_id: string;
  question: string;
  options: DialogOption[];
}

export interface TerminalBlockProps {
  ws: string;
  disabled?: boolean;
}
