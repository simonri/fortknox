import { Component, type ErrorInfo, type ReactNode } from "react";
import { GlobalError } from "@/components/shell/GlobalError";
import { captureException } from "@/lib/report-error";

interface Props {
  children: ReactNode;
}

interface State {
  error: Error | null;
}

/**
 * The outermost boundary, around the root route's providers: what Next's app/global-error.tsx caught (the root
 * layout itself throwing). Reports the error and renders GlobalError, which reloads once and then offers the manual
 * fallback.
 */
export class ErrorBoundary extends Component<Props, State> {
  constructor(props: Props) {
    super(props);
    this.state = { error: null };
  }

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  componentDidCatch(error: Error, errorInfo: ErrorInfo) {
    captureException(error, { componentStack: errorInfo.componentStack });
  }

  render() {
    if (this.state.error) return <GlobalError error={this.state.error} />;
    return this.props.children;
  }
}
